#!/usr/bin/python3
"""Pi 5/NanoPi Qualcomm finite FFT. Output is relative, uncalibrated JSONL."""
import argparse
import ctypes
from contextlib import contextmanager
import fcntl
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import time

import wc_resources

BOARD = Path('/run/wc-board/board')
DEBUG = Path('/sys/kernel/debug/wlc_wcn7850_spectral')
PHYS = Path('/sys/class/ieee80211')
LOCK = Path('/run/wc-wcn7850-spectrum.lock')
PID = Path('/run/wc-wcn7850-spectrum.pid')
MONITOR = 'wlcspmon'
# The image gives each monitor-capable radio its own down monitor at boot
# (wc-monitor create), named by probe order: mon0 on a NanoPi whose only radio
# is the WCN7850, mon1 on a Pi 5 where the onboard Broadcom takes mon0. Any one
# down monitor on this phy is reused and its own name restored afterwards.
PRESETS = {'5': (5300, 40, 5310), '6': (6455, 160, 6505)}
MAX_SECONDS = 600
INTERVAL = 0.11  # Preserve the legacy fixed-view cadence.
SWEEP_INTERVAL = 0.025  # Finite count=1; Stop/reconfigure and fresh DMA readiness at each hop.
SUPPORTED_BOARDS = ('raspberry-pi-5', 'nanopi-zero2')


def command(*args, check=True):
    return subprocess.run(args, text=True, capture_output=True, check=check, timeout=12)


def wcn_devices():
    devices = []
    for device in Path('/sys/bus/pci/devices').glob('*'):
        try:
            if (device / 'vendor').read_text().strip().lower() == '0x17cb' and \
               (device / 'device').read_text().strip().lower() == '0x1107':
                devices.append(device.resolve())
        except OSError:
            continue
    return devices


def capability():
    board = BOARD.read_text().strip() if BOARD.exists() else 'unknown'
    pci = bool(wcn_devices())
    driver = (DEBUG / 'snapshot').is_file() and (DEBUG / 'control').is_file()
    reason = None
    if board not in SUPPORTED_BOARDS:
        reason = 'Pi 5 or NanoPi Zero2 hardware profile required'
    elif not pci:
        reason = 'WCN7850 PCI device not found'
    elif not driver:
        reason = 'Finite-scan ath12k driver not installed'
    return dict(available=reason is None, reason=reason, board=board,
                wcn7850_present=pci, finite_driver=driver, max_sample_hz=10,
                calibrated_dbm=False, simultaneous_dual_band_capture=False,
                station_must_be_idle=True, experimental=True, band_sweep=True,
                sweep_profile='finite-64bin-40mhz-v1', max_sweep_window_mhz=40,
                sweep_native_bins=64, sweep_min_trigger_interval_ms=25)


def radio_preflight():
    state = capability()
    if not state['available']:
        raise RuntimeError(state['reason'])
    devices = set(wcn_devices())
    phys = [p for p in PHYS.glob('phy*') if (p / 'device').resolve() in devices]
    if len(phys) != 1:
        raise RuntimeError('Exactly one WCN7850 wiphy is required')
    phy = phys[0].name
    interfaces = list((phys[0] / 'device/net').glob('*'))
    station = []
    boot_monitor = None
    for interface in interfaces:
        info = command('iw', 'dev', interface.name, 'info').stdout
        types = [line.split()[-1] for line in info.splitlines()
                 if line.strip().startswith('type ')]
        if len(types) != 1:
            raise RuntimeError('WCN7850 interface type is unknown: ' + interface.name)
        if types[0] == 'managed':
            station.append(interface.name)
        elif types[0] == 'monitor' and interface.name != MONITOR and boot_monitor is None:
            boot_monitor = interface.name
        else:
            raise RuntimeError('Another WCN7850 interface exists: ' + interface.name)
    if len(station) != 1:
        raise RuntimeError('Exactly one WCN7850 managed interface is required')
    station = station[0]
    link = command('iw', 'dev', station, 'link').stdout
    if 'Connected to ' in link or 'link ' in link.lower() and 'connected' in link.lower():
        raise RuntimeError('WCN7850 station is associated; disconnect it before spectrum')
    if command('iw', 'dev', MONITOR, 'info', check=False).returncode == 0:
        raise RuntimeError('A WCN7850 spectrum monitor already exists')
    if boot_monitor:
        flags = json.loads(command('ip', '-j', 'link', 'show', boot_monitor).stdout)[0]['flags']
        if 'UP' in flags:
            raise RuntimeError('Existing WCN7850 monitor is active')
    return phy, station, boot_monitor


def stop_driver():
    try:
        (DEBUG / 'control').write_text('stop\n')
    except OSError:
        pass


def ignore_stop_signals():
    # SSH closure and explicit Stop can arrive together. A second SystemExit
    # during finally must not interrupt monitor/station restoration or the lease.
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, signal.SIG_IGN)


def request_stop(*_):
    ignore_stop_signals()
    raise SystemExit(0)


def stop_monitor(was_up, station, reused):
    """`reused` is the original name of the boot monitor that was borrowed, or None."""
    stop_driver()
    try:
        command('ip', 'link', 'set', MONITOR, 'down', check=False)
        if reused:
            command('ip', 'link', 'set', MONITOR, 'name', reused)
        else:
            command('iw', 'dev', MONITOR, 'del')
    finally:
        if was_up:
            command('ip', 'link', 'set', station, 'up', check=False)


@contextmanager
def reserve_radio(phy):
    """Hold the shared lease through setup, streaming and radio restoration."""
    token = wc_resources.call(dict(op='acquire', resources=[phy],
                                   owner='WCN7850 spectrum'))['token']
    attached = False
    try:
        wc_resources.call(dict(op='attach', token=token))
        attached = True
        yield
    finally:
        # An attached lease can only be finished by this same process. A failed
        # attachment releases the pending token; process exit also prunes leases.
        wc_resources.call(dict(op='finish' if attached else 'release', token=token))


def legal_channel_plan(phy, band):
    # Monitor reception is passive; disabled channels are never requested.
    # The kernel remains the authority for each actual 20 MHz retune.
    info = command('iw', 'phy', phy, 'info').stdout
    frequencies = []
    for line in info.splitlines():
        match = re.match(r'\s*\*\s+(\d+)(?:\.0+)? MHz \[\d+\](.*)', line)
        if not match or 'disabled' in match[2].lower():
            continue
        frequency = int(match[1])
        if (band == '5' and 5180 <= frequency <= 5885) or (band == '6' and 5955 <= frequency <= 7115):
            frequencies.append((frequency, 20, frequency))
    plan = sorted(set(frequencies))
    if not plan:
        raise RuntimeError('No enabled monitor channels in selected band')
    return plan


def sweep_window_plan(channels, band):
    """Aligned 40 MHz windows made only of enabled 20 MHz constituents.

    The existing qualified DMA format has 64 bins, hence 40/64 = .625 MHz.
    An 80/160 MHz window would be too coarse for a 1 MHz display with this driver.
    The kernel still approves each actual chandef; any rejected wide window splits.
    """
    enabled = {primary for primary, width, center in channels}
    bases = (5180, 5500, 5745) if band == '5' else (5955,)
    result = []
    remaining = set(enabled)
    for primary in sorted(enabled):
        if primary not in remaining:
            continue
        aligned = any(primary >= base and (primary - base) % 40 == 0 for base in bases)
        if aligned and primary + 20 in remaining:
            result.append((primary, 40, primary + 10))
            remaining.remove(primary + 20)
        else:
            result.append((primary, 20, primary))
        remaining.remove(primary)
    return result


def narrow_windows(tune):
    primary, width, center = tune
    if width != 40:
        raise ValueError('Only qualified 40 MHz sweep windows can split')
    return [(center - 10, 20, center - 10), (center + 10, 20, center + 10)]


def fresh_sample(tune, sequence, next_sample, interval):
    """Bounded retries; never publish a stale/retuned snapshot as a new window."""
    for attempt in range(3):
        try:
            now = time.monotonic()
            if now < next_sample:
                time.sleep(next_sample - now)
            next_sample = time.monotonic() + interval
            (DEBUG / 'control').write_text('sample\n')
            deadline = time.monotonic() + 0.085
            while time.monotonic() < deadline:
                sample = json.loads((DEBUG / 'snapshot').read_text())
                bins = sample.get('bins_relative')
                if (sample.get('ready') is True and type(sample.get('sequence')) is int
                        and sample['sequence'] > sequence
                        and sample.get('center_mhz') == tune[2]
                        and sample.get('width_mhz') == tune[1]
                        and isinstance(bins, list) and len(bins) == 64
                        and all(type(v) is int and 0 <= v <= 65535 for v in bins)):
                    return sample, next_sample
                time.sleep(0.005)
        finally:
            stop_driver()
    return None, next_sample


class BandSweep:
    """One completed channel cycle; None is unmeasured, zero is real data."""
    def __init__(self, band):
        self.low, self.count = (5150, 745) if band == '5' else (5925, 1200)
        self.samples = None
        self.channels = set()
        self.started = None

    def accept(self, value):
        if value.get('sweep_start') is True:
            self.samples = [None] * self.count
            self.channels.clear()
            self.started = time.monotonic()
            return None
        if value.get('sweep_end') is True:
            if self.samples is None or not self.channels:
                raise ValueError('Sweep ended without measured channels')
            frame = dict(ready=True, source='wcn7850', units='relative', calibrated=False,
                         samples=self.samples, bins=self.count, start_mhz=self.low + .5,
                         step_mhz=1., channels_measured=len(self.channels),
                         channels_skipped=value.get('channels_skipped', 0),
                         frame_hz=1/max(.001,time.monotonic()-self.started),
                         timestamp_ms=int(time.time()*1000), complete=True)
            self.samples = None
            return frame
        bins, center = value.get('bins_relative'), value.get('center_mhz')
        width = value.get('width_mhz')
        if (self.samples is None or value.get('ready') is not True
                or type(width) is not int or width not in (20, 40) or type(center) is not int
                or not self.low+width/2 <= center <= self.low+self.count-width/2
                or not isinstance(bins,list) or len(bins)!=64
                or any(type(v) is not int or not 0 <= v <= 65535 for v in bins)):
            raise ValueError('Invalid WCN channel sweep sample')
        for i, level in enumerate(bins):
            index = int(center-width/2+(i+.5)*width/len(bins)-self.low)
            prior = self.samples[index]
            self.samples[index] = level if prior is None else max(prior,level)
        self.channels.update(range(center-width//2+10, center+width//2, 20))
        return None


def tune_monitor(tune):
    # iw's 20 MHz grammar rejects an extra center-frequency argument.
    arguments = tune[:2] if tune[1] == 20 else tune
    command('iw', 'dev', MONITOR, 'set', 'freq', *(str(x) for x in arguments))


def stream(band, sweep=False):
    if os.geteuid() != 0:
        raise RuntimeError('Root is required for WCN7850 monitor control')
    preset = PRESETS[band]
    phy, station, boot_monitor = radio_preflight()
    channels = legal_channel_plan(phy, band) if sweep else [preset]
    plan = sweep_window_plan(channels, band) if sweep else [preset]
    with LOCK.open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another WCN7850 spectrum session is active') from error
        # SSH channel closure must terminate the child even if no further input arrives.
        libc = ctypes.CDLL(None)
        if libc.prctl(1, signal.SIGTERM) != 0:
            raise RuntimeError('Could not bind spectrum helper to SSH process')
        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGHUP, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        with reserve_radio(phy):
            if radio_preflight() != (phy, station, boot_monitor):
                raise RuntimeError('WCN7850 radio identity changed before setup')
            was_up = False
            monitor_created = False
            try:
                flags = command('ip', '-j', 'link', 'show', station).stdout
                was_up = 'UP' in json.loads(flags)[0].get('flags', [])
                if was_up:
                    command('ip', 'link', 'set', station, 'down')
                if boot_monitor:
                    command('ip', 'link', 'set', boot_monitor, 'name', MONITOR)
                else:
                    command('iw', 'phy', phy, 'interface', 'add', MONITOR,
                            'type', 'monitor')
                monitor_created = True
                command('ip', 'link', 'set', MONITOR, 'up')
                if not sweep:
                    tune_monitor(preset)
                PID.write_text(str(os.getpid()) + '\n')
                print('WLC_SPECTRAL_READY', flush=True)
                last = -1
                start = time.monotonic()
                next_sample = start
                current_tune = None if sweep else preset
                refused_windows = set()
                while time.monotonic() - start < MAX_SECONDS:
                    measured = skipped = 0
                    if sweep:
                        print(json.dumps(dict(sweep_start=True, channels_planned=len(channels), windows_planned=len(plan))), flush=True)
                    pending = [window for tune in plan for window in
                               (narrow_windows(tune) if tune in refused_windows else [tune])]
                    while pending:
                        tune = pending.pop(0)
                        if time.monotonic() - start >= MAX_SECONDS:
                            break
                        stop_driver()
                        try:
                            if current_tune != tune:
                                tune_monitor(tune)
                                current_tune = tune
                        except subprocess.CalledProcessError:
                            if not sweep:
                                raise
                            if tune[1] == 40:
                                refused_windows.add(tune)
                                pending[0:0] = narrow_windows(tune)
                            else:
                                skipped += 1
                            continue
                        # Do not relabel a stale DMA snapshot after a channel change.
                        sample = json.loads((DEBUG / 'snapshot').read_text())
                        last = sample.get('sequence', last)
                        sample, next_sample = fresh_sample(tune, last, next_sample,
                                                           SWEEP_INTERVAL if sweep else INTERVAL)
                        if sample is not None:
                            last = sample['sequence']
                            print(json.dumps(sample, separators=(',', ':')), flush=True)
                            measured += tune[1]//20 if sweep else 1
                        elif not sweep:
                            raise RuntimeError('WCN7850 spectral stream timed out')
                        elif tune[1] == 40:
                            refused_windows.add(tune)
                            pending[0:0] = narrow_windows(tune)
                        else:
                            skipped += 1
                    if time.monotonic() - start >= MAX_SECONDS:
                        break
                    if not measured:
                        raise RuntimeError('No valid FFT samples on any enabled channel')
                    if sweep:
                        print(json.dumps(dict(sweep_end=True, channels_measured=measured,
                                              channels_skipped=skipped)), flush=True)

            finally:
                ignore_stop_signals()
                try:
                    if monitor_created:
                        stop_monitor(was_up, station, boot_monitor)
                    elif was_up:
                        command('ip', 'link', 'set', station, 'up', check=False)
                finally:
                    PID.unlink(missing_ok=True)


def stop():
    if os.geteuid() != 0:
        raise RuntimeError('Root is required to stop WCN7850 spectrum')
    if not PID.exists():
        return
    try:
        pid = int(PID.read_text().strip())
        argv = Path('/proc', str(pid), 'cmdline').read_bytes()
        if b'wc-wcn7850-spectrum' in argv or b'wc_wcn7850_spectrum.py' in argv:
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError, ProcessLookupError):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('capability', 'stream', 'stop'))
    parser.add_argument('--band', choices=tuple(PRESETS))
    parser.add_argument('--sweep', action='store_true', help='Sweep enabled channels using qualified 40/20 MHz windows')
    args = parser.parse_args()
    try:
        if args.action == 'capability':
            print(json.dumps(capability(), separators=(',', ':')))
        elif args.action == 'stop':
            stop()
        else:
            if not args.band:
                parser.error('stream requires --band')
            stream(args.band, args.sweep)
    except (OSError, RuntimeError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired, ValueError) as error:
        print('WCN7850 spectrum: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

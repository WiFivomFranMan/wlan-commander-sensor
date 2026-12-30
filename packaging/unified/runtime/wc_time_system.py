"""Linux/chrony adapter for wc_time; never imported by the policy unit tests."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time

import wc_time


def command(*args, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=8,
                          env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'})


NEVER = 4294967295  # chronyc -c prints this for "never" (LastRx, authdata Last)
# Fields per line of `chronyc -c` output, measured on chrony 4.6.1 (Debian 13).
TRACKING_FIELDS, SOURCE_FIELDS, AUTH_FIELDS = 14, 10, 10


def chronyc_report(text):
    """Split one `chronyc -c -m tracking sources authdata` run into its parts.

    tracking is the first line; source lines start with a mode character and
    authdata lines with the source address. Anything else fails closed.
    """
    lines = [line.split(',') for line in text.splitlines() if line]
    if not lines or len(lines[0]) != TRACKING_FIELDS:
        raise ValueError('chronyc tracking report missing')
    sources = [line for line in lines[1:] if line[0] in ('^', '=', '#')]
    auth = [line for line in lines[1:] if line[0] not in ('^', '=', '#')]
    if any(len(line) != SOURCE_FIELDS for line in sources) or any(len(line) != AUTH_FIELDS for line in auth):
        raise ValueError('Unexpected chronyc report layout')
    return lines[0], sources, auth


def tracking(report, utc):
    """A fresh NTP sample from one chronyc report; None for partial/unsynchronized replies."""
    try:
        fields, sources, auth = chronyc_report(report)
        if fields[13] not in ('Normal', 'Insert second', 'Delete second') or int(fields[2]) < 1:
            return None
        selected = next(line for line in sources if line[0] == '^' and line[1] == '*')
        identity = selected[2]
        import ipaddress
        if not fields[1] or ipaddress.ip_address(fields[1]) != ipaddress.ip_address(identity):
            return None  # A MANU reference must never masquerade as fresh NTP/NTS.
        # LastRx is an age in seconds, not a wall-clock date, and survives initial large offsets.
        age = int(selected[6])
        if age == NEVER or not 0 <= age <= wc_time.FRESH_SECONDS:
            return None
        # Signed: negative when the system clock is fast of NTP time.
        correction = float(fields[4])
        delay = wc_time.finite(float(fields[10]), 0, 60)
        dispersion = wc_time.finite(float(fields[11]), 0, 60)
        skew = wc_time.finite(float(fields[9]), 0, 1e6)
        value = utc + correction
        wc_time.finite(value, wc_time.MIN_UTC, wc_time.MAX_UTC - 1)
        nts = any(line[0] == identity and line[1] == 'NTS' for line in auth)
        return dict(utc=value, error=dispersion + delay / 2, drift_ppm=max(100, skew),
                    identity=identity, sample_id=fields[3], source='nts' if nts else 'ntp')
    except (ValueError, KeyError, IndexError, StopIteration):
        return None


# chronyc is asked every 2 s while something wants the clock (a phone probe,
# the console's time view) and otherwise every minute; chrony itself updates
# every 64 s. The first request after a quiet spell refreshes at once.
ACTIVE_REFRESH_SECONDS = 2
IDLE_REFRESH_SECONDS = 60
DEMAND_SECONDS = 30


RTC_SET_TIME = 0x4024700a  # _IOW('p', 0x0a, struct rtc_time), nine 32-bit integers


class System:
    def __init__(self, root=wc_time.ROOT, runtime=wc_time.RUNTIME):
        self.root, self.runtime = Path(root), Path(runtime)
        self.boot_id = wc_time.boot_id()
        self.blocked = set()
        self.suppressed = False
        self.last_links = None
        self.last_network_refresh = -60
        self.last_network = None
        self.last_network_at = -60
        self.last_reconcile = -60
        self.consumer_failure = None
        self.last_demand = -1e9

    def demand(self):
        """Note that something wants the clock now; True when that ends a quiet spell."""
        now = self.uptime()
        idle = now - self.last_demand > DEMAND_SECONDS
        self.last_demand = now
        if idle:
            self.last_network_at = -1e9  # the next network() call asks chronyc at once
        return idle

    @staticmethod
    def utc():
        return time.time()

    @staticmethod
    def uptime():
        return wc_time.boottime()

    @staticmethod
    def stable_uptime():
        # BOOTTIME includes suspend but is frequency-adjusted by NTP. Project UTC
        # with raw oscillator elapsed time plus suspend duration instead, so a
        # pending chrony slew cannot move the target we will eventually apply.
        raw = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        awake = time.clock_gettime(time.CLOCK_MONOTONIC)
        return raw + time.clock_gettime(time.CLOCK_BOOTTIME) - awake

    def restore(self):
        self.root.mkdir(mode=0o711, parents=True, exist_ok=True)
        self.root.chmod(0o711)  # chronyd can traverse to its private drift directory.
        self.runtime.mkdir(mode=0o755, parents=True, exist_ok=True)
        self.runtime.chmod(0o755)
        epoch_path = Path('/usr/share/wc-unified/time-epoch')
        try:
            epoch = wc_time.finite(int(epoch_path.read_text()), wc_time.MIN_UTC, wc_time.MAX_UTC - 1)
        except (OSError, ValueError):
            epoch = wc_time.MIN_UTC
        manager = wc_time.ClockManager(self, self.root)
        estimates = [epoch]
        if manager.saved:
            estimates.append(manager.saved['utc'])
        if wc_time.MIN_UTC <= self.utc() < wc_time.MAX_UTC:
            estimates.append(self.utc())
        target = max(estimates)
        if abs(target - self.utc()) > 1:
            time.clock_settime(time.CLOCK_REALTIME, target)
        # Runtime readiness is never carried through a power cycle.
        (self.runtime / 'status.json').unlink(missing_ok=True)
        drift = self.root / 'chrony'
        drift.mkdir(mode=0o750, exist_ok=True)
        import shutil
        shutil.chown(drift, user='_chrony', group='_chrony')
        nts = drift / 'nts'
        nts.mkdir(mode=0o700, exist_ok=True)
        shutil.chown(nts, user='_chrony', group='_chrony')
        # The files too: an image that moves _chrony to a new ID would otherwise leave the drift file and NTS
        # cookies owned by the old ID, unreadable to chronyd.
        for path in (*drift.iterdir(), *nts.iterdir()):
            if not path.is_symlink():
                shutil.chown(path, user='_chrony', group='_chrony')
        self.configure(manager.settings, reload=False)
        return dict(quality='estimated', utc=self.utc(), certificate_ready=False)

    @staticmethod
    def chronyc(*args):
        try:
            return command('/usr/bin/chronyc', '-n', *args).stdout
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or 'command failed').strip()[:180]
            raise ValueError('chronyc ' + args[0] + ': ' + detail) from error

    def sources(self):
        text = self.chronyc('sources')
        return [line.split()[1] for line in text.splitlines() if re.match(r'^\^[*+\-?x~]\s', line)]

    def network(self):
        # Subprocesses are bounded; cache briefly to keep probe submission fast.
        now = self.uptime()
        if now - self.last_network_refresh >= 10:
            try:
                self.refresh_links()
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # No NTP route/source must not prevent an offline phone update.
            self.last_network_refresh = now
        interval = ACTIVE_REFRESH_SECONDS if now - self.last_demand <= DEMAND_SECONDS else IDLE_REFRESH_SECONDS
        if now - self.last_network_at < interval:
            if self.last_network:
                return {**self.last_network, 'utc': self.last_network['utc'] + now - self.last_network_at}
            return None
        self.last_network_at = now
        try:
            # One process for all three reports (was three, every 2 s).
            value = tracking(self.chronyc('-c', '-m', 'tracking', 'sources', 'authdata'), self.utc())
            self.last_network = value
            return value
        except (OSError, ValueError, subprocess.SubprocessError):
            self.last_network = None
            return None

    def controller_time(self, utc, reset=False):
        # chrony's manual driver accepts whole seconds. Policy includes an extra
        # second of uncertainty and never represents this as authenticated NTP.
        # Quantized one-second manual samples must not train a frequency model:
        # their quantization/jitter can masquerade as thousands of ppm of drift.
        # Resetting also avoids chrony's one-second minimum sample separation.
        # Previously learned NTP frequency correction is retained by chronyd.
        reference = self.stable_uptime()
        self.chronyc('manual', 'reset')
        self.chronyc('manual', 'on')
        projected = utc + self.stable_uptime() - reference
        value = datetime.fromtimestamp(round(projected), timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        self.chronyc('settime', value)

    def step(self, utc):
        reference = self.stable_uptime()
        # A network sample can be stale by the time a busy capture completes.
        # Seed chrony's virtual clock with the manager's BOOTTIME-projected target.
        import fcntl
        with (self.runtime / 'consumers.lock').open('a') as lock:
            os.fchmod(lock.fileno(), 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError('Certificate validation is active; clock step deferred') from error
            network = self.network()
            if not network or abs(network['utc'] - utc) > 2:
                self.controller_time(utc + self.stable_uptime() - reference)
            self.chronyc('makestep')  # One immediate step; never enables future automatic steps.
        self.last_network_at = -60

    @staticmethod
    def save_clock_chip(utc, device='/dev/rtc0'):
        """Set the board's clock chip. A board without one, or whose chip refuses, is no fault."""
        import fcntl
        import struct
        moment = datetime.fromtimestamp(round(utc), timezone.utc)
        value = struct.pack('9i', moment.second, moment.minute, moment.hour, moment.day,
                            moment.month - 1, moment.year - 1900, 0, 0, 0)
        try:
            with open(device, 'rb', buffering=0) as chip:
                fcntl.ioctl(chip, RTC_SET_TIME, value)
        except OSError:
            return False
        return True

    @contextmanager
    def maintenance(self):
        import wc_resources
        token = wc_resources.call(dict(op='acquire', resources=['clock'], owner='UTC clock correction'))['token']
        try:
            yield
        finally:
            wc_resources.call(dict(op='release', token=token))

    def network_enabled(self, enabled):
        self.suppressed = not enabled
        for address in self.sources():
            self.chronyc('selectopts', address, '-noselect' if enabled else '+noselect')
        if enabled:
            self.blocked.clear()
        command('/usr/bin/chronyc', '-n', 'reselect', check=False)

    def reject_network(self, identity):
        self.chronyc('selectopts', identity, '+noselect')
        self.blocked.add(identity)
        self.last_network_at = -60

    def configure(self, value, reload=True):
        value = wc_time.ClockManager.validate_settings(value)
        servers = list(value['servers'])
        if value['public_fallback'] and 'time.cloudflare.com' not in [item['host'] for item in servers]:
            servers.append(dict(host='time.cloudflare.com', nts=False))
        directory = self.sources_dir()
        text = ''.join('server ' + item['host'] + ' iburst auto_offline' + (' nts' if item['nts'] else '') + '\n'
                       for item in servers)
        self.write_sources(directory / 'configured.sources', text)
        if reload:
            self.chronyc('reload', 'sources')
            self.network_enabled(True)

    def sources_dir(self):
        """chronyd reads this as _chrony, so it must stay 0755 under wc-time's UMask=0077.

        mkdir(mode=0o755) is masked to 0700 by the service umask, which left chronyd
        unable to read any NTP source wc-time wrote.
        """
        directory = self.runtime / 'sources.d'
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        directory.chmod(0o755)
        return directory

    @staticmethod
    def write_sources(path, text):
        # The payload is already validated; the file is configuration, not JSON.
        path = Path(path)
        temporary = path.with_suffix('.new')
        temporary.write_text(text)
        temporary.chmod(0o644)
        os.replace(temporary, path)

    def refresh_links(self):
        servers = set()
        import ipaddress
        for path in Path('/run/systemd/netif/leases').glob('*'):
            try:
                for line in path.read_text().splitlines():
                    if line.startswith('NTP='):
                        for host in line[4:].split():
                            servers.add(str(ipaddress.ip_address(host)))
            except (OSError, ValueError):
                continue
        directory = self.sources_dir()
        text = ''.join('server ' + host + ' iburst auto_offline\n' for host in sorted(servers)[:8])
        path = directory / 'dhcp.sources'
        try:
            previous = path.read_text()
        except OSError:
            previous = None
        if text != previous:
            self.write_sources(path, text)
            self.chronyc('reload', 'sources')
        signature = []
        for name in ('/proc/net/route', '/proc/net/ipv6_route'):
            try:
                signature.append(Path(name).read_text())
            except OSError:
                signature.append('')
        signature = tuple(signature)
        if signature != self.last_links:
            self.last_links = signature
            # No configured sources is normal on offline/manual-only devices.
            command('/usr/bin/chronyc', '-n', 'online', check=False)
        # A newly resolved address must inherit any explicit owner override.
        if self.suppressed:
            self.network_enabled(False)

    def event(self, value):
        path = self.root / 'steps.jsonl'
        # Bound diagnostics without relying on a potentially incorrect wall clock.
        if path.exists() and path.stat().st_size > 262144:
            os.replace(path, self.root / 'steps.previous.jsonl')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, 'a') as stream:
            stream.write(json.dumps(value, allow_nan=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        print(json.dumps({'clock_step': value}), flush=True)

    def pause_consumers(self):
        status = wc_time.snapshot(self.runtime)
        status.update(certificate_ready=False, reason='Applying UTC correction while the sensor is idle')
        wc_time.atomic(self.runtime / 'status.json', status, mode=0o644)
        import wc_time_consumers
        wc_time_consumers.pause()

    def reconcile_consumers(self, ready):
        if self.uptime() - self.last_reconcile >= 5:
            import wc_time_consumers
            try:
                wc_time_consumers.reconcile(ready)
                self.consumer_failure = None
            except Exception as error:
                self.consumer_failure = str(error)[:240]
            self.last_reconcile = self.uptime()
        if self.consumer_failure:
            raise ValueError(self.consumer_failure)

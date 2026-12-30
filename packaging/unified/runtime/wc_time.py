#!/usr/bin/env python3
"""Shared UTC policy. A saved date is an estimate, never proof of time after reboot.

All durations, challenge lifetimes and sample ages use CLOCK_BOOTTIME. The
Linux adapter is deliberately separate: tests cannot accidentally set host time.
"""
import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import secrets
import socket
import struct
import time

ROOT = Path('/data/time')
RUNTIME = Path('/run/wc-time')
SOCKET = str(RUNTIME / 'control.sock')
MIN_UTC = 1767225600  # 2026-01-01: no sensor is older.
MAX_UTC = 4102444800  # 2100-01-01, exclusive.
BUDGET = 30.0
FRESH_SECONDS = 1200
CHECKPOINT_SECONDS = 300
CHALLENGE_SECONDS = 10
MAX_RTT = 2_000_000_000
SOURCE_ERROR = {'phone': 5.0, 'browser': 5.0, 'manual': 10.0}


def boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def finite(value, minimum=0, maximum=MAX_UTC):
    if type(value) not in (float, int) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Invalid time value')
    return value


def atomic(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '-' + secrets.token_hex(8))
    try:
        with temporary.open('x') as stream:
            os.fchmod(stream.fileno(), mode)
            json.dump(value, stream, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


class ClockManager:
    def __init__(self, backend, root=ROOT):
        self.backend, self.root = backend, Path(root)
        self.challenges = {}
        self.anchor = None
        self.pending = False
        self.conflict = None
        self.failure = None
        self.network_key = None
        self.last_save = backend.uptime()
        self.last_reading = (backend.uptime(), backend.utc())
        self.override_until = 0
        self.force_network_until = 0
        self.settings = {'public_fallback': True, 'servers': []}
        try:
            self.settings = self.validate_settings(json.loads((self.root / 'settings.json').read_text()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            self.settings = {'public_fallback': False, 'servers': []}
            self.failure = 'Saved time-server settings are unreadable; public fallback disabled until the owner repairs them'
        self.saved = self.load()
        self.estimate = (backend.uptime(), backend.utc())
        # Daemon restarts within one boot preserve provenance; a real reboot never does.
        if self.saved and self.saved.get('boot_id') == backend.boot_id:
            candidate = self.saved.get('anchor')
            if (candidate and self.valid_anchor(candidate) and candidate['at'] <= backend.uptime()
                    and candidate['raw_at'] <= self.stable_uptime()):
                self.anchor = candidate

    @staticmethod
    def valid_anchor(value):
        try:
            finite(value['utc'], MIN_UTC, MAX_UTC - 1)
            finite(value['at'], 0, 1e12)
            finite(value['raw_at'], 0, 1e12)
            finite(value['error'], 0, 1e6)
            finite(value['drift_ppm'], 100, 1e6)
            return value['source'] in (*SOURCE_ERROR, 'ntp', 'nts') and isinstance(value['principal'], str)
        except (ValueError, TypeError, KeyError):
            return False

    def load(self):
        for name in ('checkpoint.json', 'previous.json'):
            try:
                value = json.loads((self.root / name).read_text())
                if value['schema'] != 1:
                    continue
                finite(value['utc'], MIN_UTC, MAX_UTC - 1)
                if value.get('anchor') and not self.valid_anchor(value['anchor']):
                    continue
                return value
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return None

    def expected(self):
        return self.anchor['utc'] + self.stable_uptime() - self.anchor['raw_at']

    def stable_uptime(self):
        return getattr(self.backend, 'stable_uptime', self.backend.uptime)()

    def error(self):
        if not self.anchor:
            return None
        age = max(0, self.stable_uptime() - self.anchor['raw_at'])
        return (self.anchor['error'] + age * self.anchor['drift_ppm'] / 1e6
                + abs(self.expected() - self.backend.utc()))

    def status(self):
        age = max(0, self.backend.uptime() - self.anchor['at']) if self.anchor else None
        error = self.error()
        quality = ('synchronized' if age <= FRESH_SECONDS else 'holdover') if self.anchor else (
            'estimated' if MIN_UTC <= self.backend.utc() < MAX_UTC else 'unknown')
        if self.conflict:
            quality = 'conflict'
        ready = error is not None and error <= BUDGET
        reason = None if ready else ('Clock correction is pending until the sensor is idle' if self.pending else
                                    'Clock uncertainty exceeds 30 seconds; connect a paired phone or a time server'
                                    if self.anchor else 'Waiting for current time from a paired phone, browser or NTP')
        return dict(schema=1, boot_id=self.backend.boot_id, boottime_ns=int(self.backend.uptime() * 1e9),
                    utc=self.backend.utc(), quality=quality, source=self.anchor['source'] if self.anchor else 'saved/rtc',
                    source_identity=self.anchor['principal'] if self.anchor else None,
                    authenticated_source=self.anchor['source'] == 'nts' if self.anchor else False,
                    source_accuracy_assumed=bool(self.anchor and self.anchor['source'] in SOURCE_ERROR),
                    last_update_utc=self.anchor['utc'] if self.anchor else None, age_seconds=age,
                    estimated_error_seconds=error, certificate_ready=ready, reason=reason,
                    correction_pending=self.pending, conflict=self.conflict, failure=self.failure,
                    settings=self.settings)

    def checkpoint(self):
        # A raw externally changed CLOCK_REALTIME must never poison the next boot.
        utc = self.expected() if self.anchor else self.estimate[1] + self.backend.uptime() - self.estimate[0]
        if not MIN_UTC <= utc < MAX_UTC:
            return
        value = dict(schema=1, boot_id=self.backend.boot_id, utc=utc, anchor=self.anchor)
        # previous.json is only the fallback for an unreadable checkpoint.
        # Keep the last checkpoint from before this process started, written
        # once, instead of a copy of the 5-minute checkpoint every time.
        if self.saved and not getattr(self, 'previous_kept', False):
            atomic(self.root / 'previous.json', self.saved)
            self.previous_kept = True
        atomic(self.root / 'checkpoint.json', value)
        self.saved = value
        self.last_save = self.backend.uptime()
        # Only an accepted and corrected time goes into the clock chip: the next start
        # takes the later of the saved time and the chip's.
        if self.anchor and not self.pending and abs(utc - self.backend.utc()) <= 1:
            self.backend.save_clock_chip(utc)

    def probe(self, principal, source):
        if source not in SOURCE_ERROR:
            raise ValueError('Unknown controller time source')
        now = self.backend.uptime()
        self.challenges = {key: value for key, value in self.challenges.items() if now - value['at'] < CHALLENGE_SECONDS}
        if len(self.challenges) >= 128:
            raise ValueError('Too many outstanding time probes')
        nonce = secrets.token_hex(24)
        self.challenges[nonce] = dict(at=now, raw_at=self.stable_uptime(), principal=principal, source=source)
        return dict(schema=1, nonce=nonce, boot_id=self.backend.boot_id, reference_boottime_ns=int(now * 1e9))

    def sample(self, request, principal, source):
        # Consume even rejected submissions. Tokens are bound to caller, source and boot.
        challenge = self.challenges.pop(request.get('nonce'), None)
        now = self.backend.uptime()
        if (not challenge or challenge['principal'] != principal or challenge['source'] != source
                or request.get('boot_id') != self.backend.boot_id or not 0 <= now - challenge['at'] < CHALLENGE_SECONDS):
            raise ValueError('Expired, replayed or mismatched time probe; retry')
        utc_ns, rtt_ns = request.get('utc_ns'), request.get('rtt_ns')
        if type(utc_ns) is not int or type(rtt_ns) is not int or not 0 <= rtt_ns <= MAX_RTT:
            raise ValueError('Invalid controller timestamp or excessive round-trip delay')
        utc = utc_ns / 1e9 + self.stable_uptime() - challenge['raw_at']
        finite(utc, MIN_UTC, MAX_UTC - 1)
        force = request.get('force', False)
        if type(force) is not bool:
            raise ValueError('force must be a boolean')
        network = self.backend.network()
        if network and not force:
            if abs(network['utc'] - utc) > 300:
                self.conflict = dict(source=source, difference_seconds=utc - network['utc'],
                                     reason='Controller time disagrees with network time; established network time retained')
            return self.status()
        previous_principal = self.anchor['principal'] if self.anchor else None
        accepted = self.accept(utc, SOURCE_ERROR[source] + rtt_ns / 2e9 + 1, source, principal, force=force)
        if accepted:
            if force:
                self.override_until = now + 600
                self.backend.network_enabled(False)
            self.backend.controller_time(utc, reset=previous_principal != principal)
            self.correct()
            self.checkpoint()
        return self.status()

    def accept(self, utc, error, source, principal, drift_ppm=100, force=False):
        finite(utc, MIN_UTC, MAX_UTC - 1)
        finite(error, 0, 1e6)
        finite(drift_ppm, 0, 1e6)
        if self.anchor and self.error() <= BUDGET and abs(self.expected() - utc) > 300 and not force:
            self.conflict = dict(source=source, difference_seconds=utc - self.expected(),
                                 reason='The new time differs from the time this sensor trusts, so nothing was changed. To use it, set the time again and choose to use this clock even if it disagrees')
            return False
        self.anchor = dict(utc=utc, at=self.backend.uptime(), raw_at=self.stable_uptime(), error=error, source=source,
                           principal=principal, drift_ppm=max(100, drift_ppm))
        self.conflict, self.failure = None, None
        return True

    def correct(self):
        if not self.anchor:
            return
        self.pending = abs(self.expected() - self.backend.utc()) > 1
        if not self.pending:
            self.failure = None
            return
        try:
            with self.backend.maintenance():
                # Recheck immediately before the step; maintenance prevents new jobs.
                before = self.backend.utc()
                self.backend.pause_consumers()
                target = self.expected()
                self.backend.step(target)
                after = self.backend.utc()
                self.backend.event(dict(before_utc=before, after_utc=after, boot_id=self.backend.boot_id,
                                        boottime_ns=int(self.backend.uptime() * 1e9), source=self.anchor['source'],
                                        reason='Accepted UTC source; sensor idle'))
                self.pending = abs(self.expected() - after) > 1
                if self.pending:
                    self.failure = 'Chrony has not applied the requested correction; retrying while idle'
                else:
                    self.failure = None
                    self.last_save = -CHECKPOINT_SECONDS  # Save the corrected time at once, in the clock chip too.
        except Exception as error:
            # Busy, missing broker and failed chrony all leave management usable.
            self.failure = str(error)[:240]
        self.last_reading = (self.backend.uptime(), self.backend.utc())

    def tick(self):
        now, utc = self.backend.uptime(), self.backend.utc()
        previous_at, previous_utc = self.last_reading
        elapsed = now - previous_at
        if abs((utc - previous_utc) - elapsed) > 0.25 + max(0, elapsed) * 0.0006:
            if self.anchor:
                self.estimate = (now, self.expected())
            self.anchor = None
            self.pending = False
            self.failure = 'External clock change detected; waiting for a fresh time source'
            self.network_key = None
        self.last_reading = (now, utc)
        if self.override_until and now >= self.override_until:
            self.override_until = 0
            self.backend.network_enabled(True)
        network = self.backend.network()
        if network and not self.override_until:
            key = (network['identity'], network['sample_id'])
            if key != self.network_key:
                self.network_key = key
                if self.accept(network['utc'], network['error'], network['source'], network['identity'], network['drift_ppm'],
                               force=now < self.force_network_until):
                    self.force_network_until = 0
                    self.checkpoint()
                else:
                    self.backend.reject_network(network['identity'])
                    self.backend.controller_time(self.expected(), reset=True)
        self.correct()
        if now - self.last_save >= CHECKPOINT_SECONDS:
            self.checkpoint()
        return self.status()

    @staticmethod
    def validate_settings(value):
        import ipaddress
        import re
        if not isinstance(value, dict) or set(value) != {'public_fallback', 'servers'} or type(value['public_fallback']) is not bool:
            raise ValueError('Expected public_fallback and servers')
        if not isinstance(value['servers'], list) or len(value['servers']) > 8:
            raise ValueError('At most eight time servers are allowed')
        servers = []
        for server in value['servers']:
            if not isinstance(server, dict) or set(server) != {'host', 'nts'} or type(server['nts']) is not bool:
                raise ValueError('Each time server requires host and nts')
            host = server['host']
            if not isinstance(host, str) or not 1 <= len(host) <= 253:
                raise ValueError('Invalid time server')
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in host.split('.')):
                    raise ValueError('Use a DNS name or IP address, without a URL or port')
            if host in [item['host'] for item in servers]:
                raise ValueError('Duplicate time server')
            servers.append(dict(host=host, nts=server['nts']))
        return dict(public_fallback=value['public_fallback'], servers=servers)

    def configure(self, value):
        value = self.validate_settings(value)
        self.backend.configure(value)
        atomic(self.root / 'settings.json', value)
        self.settings = value
        self.network_key = None
        return self.status()

    def select_network(self):
        self.override_until = 0
        self.force_network_until = self.backend.uptime() + 600
        self.network_key = None
        self.backend.network_enabled(True)
        return self.status()

    def dispatch(self, request):
        op = request.get('op')
        principal = request.get('principal', 'local-owner')
        if not isinstance(principal, str) or not 1 <= len(principal) <= 160:
            raise ValueError('Invalid clock principal')
        # Anything asking the daemon wants a current clock: keep chronyc's 2 s
        # cadence for the next 30 s, and after a quiet spell refresh before
        # answering, so a phone never sees a minute-old sample.
        demand = getattr(self.backend, 'demand', None)
        if demand and demand():
            try:
                self.tick()
            except Exception:
                pass  # the daemon loop records tick failures; never fail the request for one
        if op == 'demand':
            return dict(ok=True)
        if op == 'status':
            return self.status()
        if op == 'probe':
            return self.probe(principal, request.get('source'))
        if op == 'sample':
            return self.sample(request, principal, request.get('source'))
        if op == 'configure':
            return self.configure(request.get('settings'))
        if op == 'select_network':
            return self.select_network()
        raise ValueError('Unknown clock operation')


def snapshot(runtime=RUNTIME, now=boottime, identity=boot_id):
    """Unprivileged, fail-closed readiness; never trust a file left by a dead daemon."""
    try:
        value = json.loads((Path(runtime) / 'status.json').read_text())
        if (value['schema'] != 1 or value['boot_id'] != identity()
                or not 0 <= now() - value['boottime_ns'] / 1e9 <= 10):
            raise ValueError('Clock status is stale')
        return value
    except (OSError, ValueError, TypeError, KeyError):
        return dict(schema=1, quality='unknown', source=None, certificate_ready=False,
                    reason='Clock manager unavailable or its status is stale', correction_pending=False)


def require_ready():
    value = snapshot()
    if value.get('certificate_ready') is not True:
        raise ValueError(value.get('reason') or 'Waiting for current UTC')
    return value


@contextmanager
def readiness_lease():
    """Short certificate operations exclude clock steps, without reserving radios."""
    import fcntl
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / 'consumers.lock').open('a') as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_SH)
        require_ready()
        yield


def call(request, path=SOCKET):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(20)
        client.connect(path)
        client.sendall(json.dumps(request, allow_nan=False).encode() + b'\n')
        raw = client.makefile('rb').readline(32769)
    if len(raw) > 32768:
        raise ValueError('Oversized clock response')
    value = json.loads(raw)
    if not value['ok']:
        raise ValueError(value['error'])
    return value['result']


def notify_consumers(backend, value):
    """A failed application restart is not evidence that the clock is wrong."""
    try:
        backend.reconcile_consumers(value['certificate_ready'])
    except Exception as error:
        value['consumer_failure'] = str(error)[:240]
    return value


# snapshot() rejects a status more than 10 s old, so an unchanged status is
# still refreshed this often; anything else changing is written at once.
STATUS_HEARTBEAT_SECONDS = 5
# Fields that move on every tick without the state changing.
VOLATILE_STATUS = ('boottime_ns', 'utc', 'age_seconds', 'estimated_error_seconds')


class StatusWriter:
    """Write status.json when it changes or the heartbeat is due, not every tick.

    The daemon ticks every second, and most of the time nothing has changed.
    """
    def __init__(self, path, clock=boottime):
        self.path, self.clock, self.last, self.at = Path(path), clock, None, None

    def write(self, value, force=False):
        stable = {k: v for k, v in value.items() if k not in VOLATILE_STATUS}
        now = self.clock()
        if force or stable != self.last or self.at is None or now - self.at >= STATUS_HEARTBEAT_SECONDS:
            atomic(self.path, value, mode=0o644)
            self.last, self.at = stable, now
            return True
        return False


async def serve(manager, runtime=RUNTIME):
    # Imported here, not at module level: snapshot() readers such as the 15 s
    # console sampler import this module, and asyncio is most of its import
    # cost (about 350 ms of CPU on a slow board).
    import asyncio
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True, mode=0o755)
    path = runtime / 'control.sock'
    path.unlink(missing_ok=True)
    status = StatusWriter(runtime / 'status.json')

    async def handle(reader, writer):
        try:
            peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack('3i', peer)
            if uid != 0:
                raise ValueError('Root clock control client required')
            raw = await asyncio.wait_for(reader.readline(), 5)
            if not raw.endswith(b'\n') or len(raw) > 16384:
                raise ValueError('Invalid clock request')
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError('Clock request must be an object')
            result = manager.dispatch(request)
            status.write(manager.status(), force=True)
            response = dict(ok=True, result=result)
        except Exception as error:
            response = dict(ok=False, error=str(error)[:240])
        writer.write(json.dumps(response, allow_nan=False).encode() + b'\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=str(path), limit=16384)
    path.chmod(0o600)
    stop = asyncio.Event()
    import signal
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with server:
            while not stop.is_set():
                try:
                    value = manager.tick()
                    status.write(value)
                except Exception as error:
                    manager.failure = str(error)[:240]
                    value = manager.status()
                    value['certificate_ready'] = False
                    value['reason'] = 'Clock maintenance failed; check service diagnostics'
                value = notify_consumers(manager.backend, value)
                status.write(value)
                try:
                    await asyncio.wait_for(stop.wait(), 1)
                except asyncio.TimeoutError:
                    pass
    finally:
        manager.checkpoint()
        path.unlink(missing_ok=True)
        (runtime / 'status.json').unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['daemon', 'restore', 'status', 'ready', 'request'])
    parser.add_argument('payload', nargs='?')
    parser.add_argument('--controller', default='interactive')
    args = parser.parse_args()
    try:
        if args.command == 'ready':
            value = require_ready()
        elif args.command == 'status':
            value = snapshot()
        elif args.command == 'request':
            import re
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', args.controller):
                raise ValueError('Invalid controller identity')
            request = json.loads(args.payload or '{}')
            request['principal'] = 'ssh:' + os.environ.get('SUDO_USER', 'root') + ':' + args.controller
            value = call(request)
        else:
            from wc_time_system import System
            system = System()
            if args.command == 'restore':
                value = system.restore()
            else:
                import asyncio
                asyncio.run(serve(ClockManager(system)))
                return
        print(json.dumps(value, allow_nan=False))
    except Exception as error:
        print(json.dumps({'error': str(error)[:240]}))
        raise SystemExit(1)


if __name__ == '__main__':
    main()

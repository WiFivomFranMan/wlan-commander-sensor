"""Optional monitoring add-on: Grafana + Prometheus as one verified bundle on DATA.

The base image ships no Grafana or Prometheus. The owner installs a single
read-only squashfs, by download or upload, and it must match the SHA-256 and
size this firmware pins. It lives on DATA, so it costs no root space and
survives A/B slot switches and OTA. Enabling mounts it at /opt/wc-monitoring
and starts the two services; disabling stops them and unmounts it. Nothing
runs, and nothing is mounted, while it is not installed or disabled.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

import wc_runtime
from wc_identity import atomic

PIN = Path('/usr/share/wc-unified/monitoring-addon.json')
DATA = Path('/data')
MONITORING = Path('/data/monitoring')
BASE = MONITORING/'addon'
BUNDLE = BASE/'monitoring.squashfs'
RECORD = BASE/'installed.json'
MOUNT = Path('/opt/wc-monitoring')
MOUNT_UNIT = 'opt-wc\\x2dmonitoring.mount'
SERVICES = ('wc-grafana.service', 'wc-prometheus.service')
CLI = '/usr/local/sbin/wc-monitoring'
# DATA must keep this much free after the bundle is written.
RESERVE = 512 * 1024**2
CHUNK = 1024**2
PROGRESS_INTERVAL = 2.0


def pin():
    value = json.loads(PIN.read_text())
    if (type(value.get('bytes')) is not int or value['bytes'] <= 0 or len(value.get('sha256', '')) != 64
            or not str(value.get('url', '')).startswith('https://')):
        raise ValueError('This firmware has no valid monitoring add-on pin')
    return value


def command(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=60)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installed():
    """The pinned bundle is on DATA. Reads two small files, never the bundle."""
    try:
        expected = pin()
        record = json.loads(RECORD.read_text())
        return (record.get('sha256') == expected['sha256'] and BUNDLE.is_file()
                and BUNDLE.stat().st_size == expected['bytes'])
    except (OSError, ValueError):
        return False


def verify():
    expected = pin()
    if not installed() or digest(BUNDLE) != expected['sha256']:
        raise ValueError('The monitoring add-on on this sensor is damaged; remove it and install it again')


def active():
    return any(command('systemctl', 'is-active', '--quiet', unit, check=False).returncode == 0 for unit in SERVICES)


def progress():
    try:
        return json.loads(wc_runtime.path('wc-monitoring', 'install.json').read_text())
    except (OSError, ValueError):
        return None


def report(**value):
    wc_runtime.live_write(wc_runtime.path('wc-monitoring', 'install.json'), json.dumps(dict(value, time=time.time())) + '\n')


def status():
    expected = pin()
    try:
        free = shutil.disk_usage(DATA).free
    except OSError:
        free = None
    return dict(version=expected['version'], bytes=expected['bytes'], unpacked_bytes=expected['unpacked_bytes'],
                sha256=expected['sha256'], url=expected['url'], filename=expected['filename'],
                installed=installed(), active=active(), progress=progress(), data_free=free,
                space_required=expected['bytes'] + RESERVE)


def require_space(needed):
    free = shutil.disk_usage(DATA).free
    if free < needed + RESERVE:
        raise ValueError(f'Not enough space on the data partition: free at least '
                         f'{(needed + RESERVE - free + 1024**2 - 1) // 1024**2} MiB first')


class Receiver:
    """Write a bundle to DATA while hashing it; keep it only if it matches the pin."""

    def __init__(self):
        if not os.path.ismount(DATA):
            raise ValueError('Persistent DATA is not mounted')
        self.expected = pin()
        BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (BASE/'.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise ValueError('Another add-on installation is in progress') from None
        try:
            require_space(self.expected['bytes'])
        except ValueError:
            self.close()
            raise
        self.incoming = BASE/'.incoming'
        self.stream = self.incoming.open('wb')
        self.hash = hashlib.sha256()
        self.received = 0

    def feed(self, chunk):
        self.received += len(chunk)
        if self.received > self.expected['bytes']:
            self.abort()
            raise ValueError('This file is larger than the monitoring add-on this firmware accepts')
        self.hash.update(chunk)
        self.stream.write(chunk)

    def finish(self):
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        if self.received != self.expected['bytes'] or self.hash.hexdigest() != self.expected['sha256']:
            self.abort()
            raise ValueError('This file is not the monitoring add-on pinned by this firmware '
                             f'(version {self.expected["version"]}, SHA-256 {self.expected["sha256"][:12]}…); nothing was installed')
        os.replace(self.incoming, BUNDLE)
        atomic(RECORD, json.dumps(dict(version=self.expected['version'], sha256=self.expected['sha256'],
                                       bytes=self.expected['bytes'], installed_at=time.time())) + '\n')
        self.close()
        return dict(installed=True, version=self.expected['version'])

    def abort(self):
        if not self.stream.closed:
            self.stream.close()
        self.incoming.unlink(missing_ok=True)
        self.close()

    def close(self):
        if not self.lock.closed:
            self.lock.close()


def download():
    """Fetch the pinned bundle. Runs as a transient unit started by the console."""
    import httpx
    receiver = Receiver()
    expected = receiver.expected
    report(state='downloading', received=0, total=expected['bytes'])
    try:
        last = 0.0
        with httpx.stream('GET', expected['url'], timeout=60, follow_redirects=True) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(CHUNK):
                receiver.feed(chunk)
                if time.monotonic() - last >= PROGRESS_INTERVAL:
                    last = time.monotonic()
                    report(state='downloading', received=receiver.received, total=expected['bytes'])
        report(state='verifying', received=receiver.received, total=expected['bytes'])
        result = receiver.finish()
        report(state='installed', received=receiver.received, total=expected['bytes'])
        return result
    except BaseException as error:
        receiver.abort()
        message = str(error) if isinstance(error, ValueError) else 'Download failed: the sensor could not fetch the add-on. Upload the file instead if it has no Internet access.'
        report(state='failed', error=message, total=expected['bytes'])
        raise


# Where a phone relays the add-on to a sensor without Internet access (SFTP as
# the sensor login), before running `sudo -n wc-monitoring install-file PATH`.
RELAY = Path('/data/home/wlanpi')


def relay_path(path):
    """The only file install-file accepts: RELAY/<pinned filename>, a regular file on DATA."""
    expected = RELAY/pin()['filename']
    if str(path) != str(expected):
        raise ValueError(f'Copy the add-on to {expected} and install that file')
    info = os.lstat(expected)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('The add-on file must be a regular file, not a link or folder')
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if info.st_dev != os.stat(BASE).st_dev:
        raise ValueError('The add-on file must be on the data partition')
    return expected


def install_file(path):
    """Validate now, then hash and install in a background job; returns progress."""
    path = relay_path(path)
    if installed():
        raise ValueError('The monitoring add-on is already installed')
    with (BASE/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another add-on installation is in progress') from None
    report(state='starting', received=0, total=os.lstat(path).st_size)
    command('systemd-run', '--quiet', '--collect', '--unit=wc-monitoring-install', '--property=TimeoutStopSec=15s',
            CLI, 'install-file-job', str(path))
    return progress()


def install_file_job(path):
    """Hash the relayed file in place; on a match rename it into place (no copy, no extra space)."""
    expected = pin()
    path = relay_path(path)
    with (BASE/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            report(state='failed', error='Another add-on installation is in progress', total=expected['bytes'])
            raise ValueError('Another add-on installation is in progress') from None
        total = os.lstat(path).st_size
        report(state='verifying', received=0, total=total)
        hash, received, last = hashlib.sha256(), 0, 0.0
        try:
            with open(path, 'rb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW)) as stream:
                while chunk := stream.read(CHUNK):
                    hash.update(chunk)
                    received += len(chunk)
                    if time.monotonic() - last >= PROGRESS_INTERVAL:
                        last = time.monotonic()
                        report(state='verifying', received=received, total=total)
            if received != expected['bytes'] or hash.hexdigest() != expected['sha256']:
                raise ValueError('This file is not the monitoring add-on pinned by this firmware '
                                 f'(version {expected["version"]}); it was deleted and nothing was installed')
            os.chown(path, 0, 0)
            os.chmod(path, 0o600)
            os.replace(path, BUNDLE)
            atomic(RECORD, json.dumps(dict(version=expected['version'], sha256=expected['sha256'],
                                           bytes=expected['bytes'], installed_at=time.time())) + '\n')
        except BaseException as error:
            Path(path).unlink(missing_ok=True)
            report(state='failed', received=received, total=total,
                   error=str(error) if isinstance(error, ValueError) else 'The add-on file could not be read')
            raise
        report(state='installed', received=received, total=total)
        return dict(installed=True, version=expected['version'])


def start_download():
    if installed():
        raise ValueError('The monitoring add-on is already installed')
    require_space(pin()['bytes'])
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (BASE/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another add-on installation is in progress') from None
    report(state='starting', total=pin()['bytes'])
    command('systemd-run', '--quiet', '--collect', '--unit=wc-monitoring-install', '--property=TimeoutStopSec=15s',
            CLI, 'download')
    return progress()


def stop():
    command('systemctl', 'stop', *SERVICES, check=False)
    command('systemctl', 'stop', MOUNT_UNIT, check=False)
    if os.path.ismount(MOUNT):
        raise ValueError('The monitoring add-on is still in use; try again')


def remove(delete_data=False):
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (BASE/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('An add-on installation is in progress') from None
        stop()
        RECORD.unlink(missing_ok=True)
        BUNDLE.unlink(missing_ok=True)
        (BASE/'.incoming').unlink(missing_ok=True)
    if delete_data:
        for name in ('grafana', 'prometheus'):
            shutil.rmtree(MONITORING/name, ignore_errors=True)
    return dict(installed=False, data_deleted=bool(delete_data))


def cli_status():
    """The phone-relay contract (tests/fixtures/monitoring-addon-status.json)."""
    import wc_console
    value = dict(schema=1, relay_dir=str(RELAY), **status())
    value['enabled'] = bool(wc_console.dashboards()['enabled'])
    return value


def cli_enable(enabled):
    """The console card's own path; the origin is the one the owner last used."""
    import wc_console
    try:
        origin = json.loads((wc_console.CONFIG/'monitoring.json').read_text())['origin']
    except (OSError, ValueError, KeyError):
        origin = 'https://' + __import__('socket').gethostname()
    wc_console.monitoring(enabled, origin)
    return cli_status()


def main():
    import sys
    args = sys.argv[1:]
    if args == ['download']:
        result = download()
    elif args == ['status']:
        result = cli_status()
    elif len(args) == 2 and args[0] == 'install-file':
        result = install_file(args[1])
    elif len(args) == 2 and args[0] == 'install-file-job':
        result = install_file_job(args[1])
    elif args in (['enable'], ['disable']):
        result = cli_enable(args == ['enable'])
    else:
        raise ValueError('usage: wc-monitoring status|install-file PATH|enable|disable|download')
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as error:
        raise SystemExit(str(error).splitlines()[0] if str(error) else 'The monitoring add-on request failed')
    except subprocess.SubprocessError:
        raise SystemExit('A system service did not respond; try again')

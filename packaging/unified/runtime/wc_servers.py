"""Timed, on-demand LAN throughput listeners with explicit autostart."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import wc_resources
import wc_orb

SETTINGS = Path('/data/settings/test-servers.json')
REQUESTS = Path('/run/wc-tools/requests')
SERVERS = {
    'iperf3': {'binary': '/usr/bin/iperf3', 'port': 5201},
    'xfr': {'binary': '/usr/local/bin/xfr', 'port': 5202},
}
SECONDS = 15 * 60


def _server(kind):
    if kind not in SERVERS:
        raise ValueError('unknown test server')
    return SERVERS[kind]


def _unit(kind):
    _server(kind)
    return 'wc-server-' + kind + '.service'


def _config():
    if not SETTINGS.exists():
        return {}
    value = json.loads(SETTINGS.read_text())
    if not isinstance(value, dict):
        raise ValueError('invalid test server settings')
    return value


def _save(config):
    SETTINGS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = SETTINGS.with_suffix('.new')
    with temp.open('w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(config, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, SETTINGS)
    directory = os.open(SETTINGS.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)                       # the rename itself survives a power cut
    finally:
        os.close(directory)


def _address(interface):
    if not isinstance(interface, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', interface) or interface.startswith('-'):
        raise ValueError('invalid network interface')
    result = subprocess.run(['ip', '-json', 'address', 'show', 'dev', interface],
                            check=True, capture_output=True, text=True, timeout=5)
    entries = json.loads(result.stdout)
    if len(entries) != 1 or entries[0].get('ifname') != interface or interface == 'lo':
        raise ValueError('network interface is unavailable')
    addresses = [a['local'] for a in entries[0].get('addr_info', [])
                 if a.get('family') == 'inet' and a.get('scope') in ('global', 'link')]
    if not addresses:
        raise ValueError('interface has no IPv4 address')
    return addresses[0]


def status():
    settings = _config()
    result = []
    for kind, spec in SERVERS.items():
        active = subprocess.run(['systemctl', 'is-active', '--quiet', _unit(kind)],
                                timeout=5).returncode == 0
        result.append({'id': kind, 'port': spec['port'],
                       'installed': Path(spec['binary']).is_file(), 'active': active,
                       'autostart': bool(settings.get(kind, {}).get('autostart', False)),
                       'interface': settings.get(kind, {}).get('interface')})
    return result


def interfaces():
    report = subprocess.run(['ip', '-json', 'address', 'show'], check=True,
                            capture_output=True, text=True, timeout=5)
    result = []
    for entry in json.loads(report.stdout):
        name = entry.get('ifname', '')
        if name == 'lo' or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', name):
            continue
        addresses = [a.get('local') for a in entry.get('addr_info', [])
                     if a.get('family') == 'inet' and a.get('scope') in ('global', 'link')]
        if addresses:
            result.append({'interface': name, 'address': addresses[0]})
    return result


def start(kind, interface, autostart=False):
    spec = _server(kind)
    if not Path(spec['binary']).is_file():
        raise ValueError(kind + ' is not installed')
    address = _address(interface)
    if subprocess.run(['systemctl', 'is-active', '--quiet', _unit(kind)], timeout=5).returncode == 0:
        raise wc_resources.BusyError(kind + ' is already running')
    lease = wc_resources.call({'op': 'acquire', 'resources': ['tool-' + kind],
                               'owner': kind + ' LAN server', 'job': kind})
    REQUESTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    request = REQUESTS / (kind + '-server.json')
    ready = REQUESTS / (kind + '-server.ready')
    ready.unlink(missing_ok=True)
    try:
        with request.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({'token': lease['token'], 'address': address}, stream)
        command = ['systemd-run', '--quiet', '--collect', '--service-type=exec',
                   '--unit=' + _unit(kind), '--property=KillMode=mixed',
                   '--property=TimeoutStopSec=10s']
        if not autostart:
            command += ['--property=RuntimeMaxSec=' + str(SECONDS) + 's']
        command += ['/usr/bin/python3', '/usr/local/lib/wc-unified/wc_servers.py', 'worker', kind]
        subprocess.run(command, check=True, capture_output=True, timeout=15)
        for _ in range(50):
            if ready.exists() and ready.read_text() == lease['token']:
                return {'id': kind, 'active': True, 'address': address,
                        'port': spec['port'], 'expires_in': None if autostart else SECONDS}
            if subprocess.run(['systemctl', 'is-active', '--quiet', _unit(kind)]).returncode:
                raise ValueError(kind + ' stopped while it was starting. Another program may be using its port; stop that and try again.')
            time.sleep(.1)
        raise ValueError(kind + ' did not start in time. Wait a moment and try again.')
    except BaseException:
        subprocess.run(['systemctl', 'stop', _unit(kind)], capture_output=True, timeout=20)
        wc_resources.call({'op': 'release', 'token': lease['token']})
        raise
    finally:
        request.unlink(missing_ok=True)


def stop(kind):
    done = subprocess.run(['systemctl', 'stop', _unit(kind)], timeout=20)
    if done.returncode not in (0, 5):    # 5: there is no such unit, so the listener is not running
        done.check_returncode()
    return {'id': kind, 'active': False}


def set_autostart(kind, enabled, interface):
    _server(kind)
    _address(interface)
    if type(enabled) is not bool:
        raise ValueError('autostart must be boolean')
    config = _config()
    config[kind] = {'autostart': enabled, 'interface': interface}
    _save(config)
    return {'id': kind, **config[kind]}


def autostart():
    for kind, selection in _config().items():
        if kind in SERVERS and selection.get('autostart'):
            # network-online.target is intentionally nonblocking on this image.
            # Wait for DHCP on only the interface selected by the owner.
            for attempt in range(30):
                try:
                    start(kind, selection['interface'], autostart=True)
                    break
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    if attempt == 29:
                        print('WLAN Commander: failed to start ' + kind + ': ' + str(error), flush=True)
                    else:
                        time.sleep(2)


def worker(kind):
    spec = _server(kind)
    request = REQUESTS / (kind + '-server.json')
    data = json.loads(request.read_text())
    request.unlink()
    address = data['address']
    if not re.fullmatch(r'[0-9.]{7,15}', address):
        raise ValueError('invalid bound address')
    token = data['token']
    wc_resources.call({'op': 'validate', 'token': token, 'resources': ['tool-' + kind]})
    wc_resources.call({'op': 'attach', 'token': token})
    args = ([spec['binary'], '-s', '-B', address, '-p', str(spec['port'])]
            if kind == 'iperf3' else
            [spec['binary'], '--no-tui', '--no-update-check', 'serve', '--no-mdns',
             '--bind', address, '-p', str(spec['port']), '--rate-limit', '2',
             '--max-duration', '60s'])
    hold = wc_orb.hold(kind, SECONDS)
    try:
        child = subprocess.Popen(args, start_new_session=True)
    except BaseException:
        wc_orb.release(hold)
        raise
    ready = REQUESTS / (kind + '-server.ready')

    def terminate(_signum, _frame):
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        time.sleep(.5)
        if child.poll() is not None:
            return child.returncode or 1
        with ready.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(token)
        return child.wait()
    finally:
        ready.unlink(missing_ok=True)
        try:
            if child.poll() is None:
                terminate(None, None)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        finally:
            wc_orb.release(hold)


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['autostart']:
        autostart()
    elif len(sys.argv) == 3 and sys.argv[1] == 'worker':
        raise SystemExit(worker(sys.argv[2]))
    else:
        raise SystemExit('usage: wc_servers.py autostart | worker <server>')

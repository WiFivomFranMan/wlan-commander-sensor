"""Transactional network modes using networkd and the shared resource registry."""
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import time

import wc_capabilities
import wc_mode_plan as plans
import wc_resources

SOCKET = '/run/wc-modes/control.sock'
DESIRED = Path('/data/settings/network-mode.json')


def atomic(path, value, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix('.new')
    with temporary.open('w') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Controller:
    def __init__(self, driver, desired=DESIRED, broker=wc_resources.call):
        self.driver, self.desired, self.broker = driver, desired, broker
        self.current = {'mode': 'classic'}
        self.resources = []
        self.token = None
        self.error = None

    def status(self):
        return dict(mode=self.current['mode'], config={k: v for k, v in self.current.items() if k != 'passphrase'},
                    error=self.error, persistent=self.current['mode'] != 'server')

    def _release_to(self, resources):
        if resources:
            self.broker(dict(op='resize', token=self.token, resources=resources))
        else:
            self.broker(dict(op='finish', token=self.token))
            self.token = None
        self.resources = resources

    def change(self, spec, persist=True):
        prepared = self.driver.prepare(spec)  # All validation precedes teardown.
        wanted = prepared['resources'] if spec['mode'] != 'classic' else []
        previous_saved = self.desired.read_text() if self.desired.exists() else None
        union = sorted(set(self.resources + wanted + ['network', 'maintenance']))
        if self.token:
            self.broker(dict(op='resize', token=self.token, resources=union))
        else:
            self.token = self.broker(dict(op='acquire', resources=union, owner='Network mode (switch to Classic to stop)', job='network-mode'))['token']
            try:
                self.broker(dict(op='attach', token=self.token))
            except BaseException:
                self.broker(dict(op='release', token=self.token))
                self.token = None
                raise
        previous, old_resources = self.current, self.resources
        persisted = False
        try:
            self.driver.clear()
            self.driver.activate(prepared)
            self.driver.state(spec['mode'])
            if persist:
                saved = spec if prepared['persistent'] else {'mode': 'classic'}
                atomic(self.desired, json.dumps(saved) + '\n')
                persisted = True
            self.current = dict(spec)
            self.error = None
            self._release_to(wanted)
        except Exception as error:
            self.error = str(error)
            try:
                self.driver.clear()
                self.driver.activate(self.driver.prepare(previous))
                self.current = previous
                self.driver.state(previous['mode'])
                if persisted:
                    if previous_saved is None:
                        self.desired.unlink(missing_ok=True)
                    else:
                        atomic(self.desired, previous_saved)
                self._release_to(old_resources)
            except Exception as restore_error:
                # Retain the entire union: no capture may reuse a partly restored radio.
                self.resources = union
                self.current = {'mode': 'error'}
                self.error += '; restoration failed: ' + str(restore_error)
            raise ValueError('Mode transition failed: ' + self.error) from error
        return self.status()


class NetworkDriver:
    def __init__(self):
        self.runtime = Path('/run/wc-modes')
        self.network = Path('/run/systemd/network')
        self.children = []
        self.affected = []
        self.radio_states = {}
        self.ap_created = False
        self.bridge_created = False
        self.forward_before = None
        journal = self.runtime / 'owned.json'
        if journal.exists():
            owned = json.loads(journal.read_text())
            self.radio_states = {plans.interface(k): bool(v) for k, v in owned['radios'].items()}
            self.affected = owned['affected']
            self.ap_created = owned['ap']
            self.bridge_created = owned['bridge']
            self.forward_before = owned['forward']

    def journal(self):
        atomic(self.runtime / 'owned.json', json.dumps(dict(radios=self.radio_states,
               affected=self.affected, ap=self.ap_created, bridge=self.bridge_created, forward=self.forward_before)))

    def run(self, *args, **kwargs):
        return subprocess.run(list(args), check=True, capture_output=True, text=True, timeout=15, **kwargs)

    def prepare(self, spec):
        prepared = plans.plan(spec)
        for name in [spec.get('ethernet'), *(spec.get('tethers') or [])]:
            if name and (not (Path('/sys/class/net') / name).exists() or
                         (Path('/sys/class/net') / name / 'phy80211').exists()):
                raise ValueError('selected wired/tether interface is unavailable: ' + name)
        if prepared.get('source_interface'):
            radio = next((r for r in wc_capabilities.radio_inventory()
                          if prepared['source_interface'] in r['interfaces'] and r['verified']), None)
            if not radio or 'AP' not in radio['modes']:
                raise ValueError('selected radio does not support AP mode')
            channel = next((c for c in radio['frequencies'] if c['mhz'] == prepared['frequency']), None)
            if not channel or channel['disabled'] or channel['no_ir'] or channel['radar']:
                raise ValueError('selected channel is not available for an AP')
            prepared['phy'] = radio['resource']
            prepared['resources'].append(radio['resource'])
        if prepared['serial'] and not Path(prepared['serial']['device']).is_char_device():
            raise ValueError('USB serial adapter is not connected')
        return prepared

    def spawn(self, *args):
        child = subprocess.Popen(list(args), start_new_session=True)
        self.children.append(child)
        return child

    def state(self, mode):
        atomic(Path('/run/wc-board/mode'), mode + '\n', mode=0o644)

    def activate(self, plan):
        if plan['mode'] == 'classic':
            return
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.network.mkdir(parents=True, exist_ok=True)
        self.affected = plan['affected']
        self.forward_before = Path('/proc/sys/net/ipv4/ip_forward').read_text().strip()
        if plan['mode'] == 'bridge' and (Path('/sys/class/net') / plans.BRIDGE).exists():
            raise ValueError('an unowned bridge interface already exists')
        self.bridge_created = plan['mode'] == 'bridge'
        if plan.get('phy'):
            for interface in Path('/sys/class/net').iterdir():
                phy = interface / 'phy80211'
                if phy.exists() and phy.resolve().name == plan['phy']:
                    up = bool(int((interface / 'flags').read_text().strip(), 16) & 1)
                    self.radio_states[interface.name] = up
            self.journal()
            for name, up in self.radio_states.items():
                if up:
                    self.run('ip', 'link', 'set', name, 'down')
            if (Path('/sys/class/net') / plans.AP_INTERFACE).exists():
                raise ValueError('an unowned AP interface already exists')
            self.ap_created = True
            self.journal()
            self.run('iw', 'phy', plan['phy'], 'interface', 'add', plans.AP_INTERFACE, 'type', '__ap')
        self.journal()
        for filename, contents in plan['network_files'].items():
            atomic(self.network / filename, contents, mode=0o644)
        self.run('networkctl', 'reload')
        for name in self.affected:
            for _ in range(30):
                if (Path('/sys/class/net') / name).exists():
                    break
                time.sleep(.1)
            self.run('networkctl', 'reconfigure', name)
        if plan['hostapd']:
            config = self.runtime / 'hostapd.conf'
            atomic(config, plan['hostapd'])
            self.spawn('/usr/sbin/hostapd', str(config))
            for _ in range(100):
                result = subprocess.run(['/usr/sbin/hostapd_cli', '-p', str(self.runtime / 'hostapd'), 'status'],
                                        capture_output=True, text=True, timeout=2)
                if 'state=ENABLED' in result.stdout:
                    break
                if any(child.poll() is not None for child in self.children):
                    raise ValueError('AP service failed; inspect the mode journal')
                time.sleep(.2)
            else:
                raise ValueError('AP did not become ready')
        expected = {}
        if plan['hostapd']:
            expected[plans.AP_INTERFACE] = '172.16.43.1'
        if plan['tftp']:
            expected[next(name for name in self.affected if name != plans.AP_INTERFACE)] = '172.16.42.1'
        for interface, address in expected.items():
            for _ in range(50):
                links = json.loads(self.run('ip', '-j', 'address', 'show', 'dev', interface).stdout)
                addresses = [a.get('local') for link in links for a in link.get('addr_info', [])]
                if address in addresses:
                    break
                time.sleep(.1)
            else:
                raise ValueError('networkd did not configure the mode address on ' + interface)
        if plan['serial']:
            serial = plan['serial']
            address = '172.16.43.1' if plan['hostapd'] else '172.16.42.1'
            config = self.runtime / 'ser2net.yaml'
            atomic(config, plans.console_config(serial, address))
            self.spawn('/usr/sbin/ser2net', '-n', '-c', str(config))
        if plan['tftp']:
            directory = Path('/data/tftp')
            directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            import pwd
            user = pwd.getpwnam('wlanpi')
            os.chown(directory, user.pw_uid, user.pw_gid)
            self.spawn('/usr/sbin/atftpd', '--daemon', '--no-fork', '--user', 'wlanpi',
                       '--bind-address', '172.16.42.1', str(directory))
        time.sleep(.5)
        if any(child.poll() is not None for child in self.children):
            raise ValueError('mode service exited during startup')

    def clear(self):
        errors = []
        for child in self.children:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                except ProcessLookupError:
                    pass
        self.children.clear()
        for path in self.network.glob('05-wc-mode-*'):
            path.unlink()
        try:
            self.run('networkctl', 'reload')
            if self.ap_created:
                if (Path('/sys/class/net') / plans.AP_INTERFACE).exists():
                    self.run('iw', 'dev', plans.AP_INTERFACE, 'del')
                self.ap_created = False
            if self.bridge_created and (Path('/sys/class/net') / plans.BRIDGE).exists():
                self.run('ip', 'link', 'delete', plans.BRIDGE)
                self.bridge_created = False
            for name in self.affected:
                if name not in (plans.AP_INTERFACE, plans.BRIDGE) and (Path('/sys/class/net') / name).exists():
                    self.run('networkctl', 'reconfigure', name)
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
        for name, up in self.radio_states.items():
            try:
                self.run('ip', 'link', 'set', name, 'up' if up else 'down')
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(str(error))
        if self.forward_before is not None:
            try:
                Path('/proc/sys/net/ipv4/ip_forward').write_text(self.forward_before + '\n')
            except OSError as error:
                errors.append(str(error))
        if errors:
            self.journal()
            raise ValueError('Mode cleanup failed: ' + '; '.join(errors))
        self.radio_states.clear()
        self.affected.clear()
        self.forward_before = None
        (self.runtime / 'owned.json').unlink(missing_ok=True)


def call(request):
    return wc_resources.call(request, SOCKET, timeout=120)


def serve():
    if os.geteuid() != 0:
        raise ValueError('root required')
    driver = NetworkDriver()
    controller = Controller(driver)
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Reclaim only resources recorded by our previous process before stale-file cleanup.
    for name in driver.radio_states:
        phy = Path('/sys/class/net') / name / 'phy80211'
        if phy.exists():
            controller.resources.append(phy.resolve().name)
    driver.state('classic')
    try:
        controller.change({'mode': 'classic'}, persist=False)
        if DESIRED.exists():
            wanted = json.loads(DESIRED.read_text())
            if wanted.get('mode') != 'classic':
                controller.change(wanted, persist=False)
    except Exception as error:
        controller.error = str(error)
    path = Path(SOCKET)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(SOCKET)
        path.chmod(0o600)
        server.listen(8)
        server.settimeout(1)
        notify = os.environ.get('NOTIFY_SOCKET')
        if notify:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                client.connect('\0' + notify[1:] if notify.startswith('@') else notify)
                client.sendall(b'READY=1')
        try:
            while not stopping:
                if any(child.poll() is not None for child in driver.children):
                    try:
                        controller.change({'mode': 'classic'})
                        controller.error = 'A mode service exited; restored Classic mode'
                    except Exception as error:
                        controller.error = str(error)
                try:
                    connection, _ = server.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(2)
                    try:
                        _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        if uid != 0:
                            raise ValueError('root control client required')
                        raw = connection.makefile('rb').readline(16385)
                        if not raw.endswith(b'\n') or len(raw) > 16384:
                            raise ValueError('invalid mode request')
                        request = json.loads(raw)
                        if not isinstance(request, dict):
                            raise ValueError('mode request must be an object')
                        if request.get('op') == 'status':
                            result = controller.status()
                        elif request.get('op') == 'credentials':
                            result = {key: controller.current.get(key) for key in ('mode', 'ssid', 'passphrase')}
                        elif request.get('op') == 'change':
                            result = controller.change(request.get('config'))
                        else:
                            raise ValueError('unknown mode operation')
                        response = dict(ok=True, result=result)
                    except Exception as error:
                        response = dict(ok=False, status=409 if isinstance(error, wc_resources.BusyError) else 400,
                                        error=str(error))
                    try:
                        connection.sendall(json.dumps(response).encode() + b'\n')
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # The transaction result is still available through status.
        finally:
            if controller.token or driver.affected or driver.radio_states:
                controller.change({'mode': 'classic'}, persist=False)
            path.unlink(missing_ok=True)


if __name__ == '__main__':
    serve()

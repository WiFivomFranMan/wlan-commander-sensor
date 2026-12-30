"""Owner-controlled Bluetooth input pairing; no credentials or bonds in RAM reports.

The controller runs only on the agent's GLib thread. HTTP uses a private,
root-only Unix socket, never a shell or a user-supplied D-Bus object path.
"""
import json
import re
import secrets
import socket
import time
from pathlib import Path

SOCKET = '/run/wc-bluetooth/control.sock'
ADAPTERS = Path('/sys/class/bluetooth')
DISABLED = Path('/data/settings/bluetooth-disabled')
HID_UUIDS = {'00001124-0000-1000-8000-00805f9b34fb',
             '00001812-0000-1000-8000-00805f9b34fb'}
WINDOW_SECONDS = 120
HEARTBEAT_SECONDS = 20


class Conflict(ValueError):
    pass


def rpc(op, owner='', **values):
    payload = json.dumps(dict(op=op, owner=owner, **values)).encode() + b'\n'
    if len(payload) > 4096:
        raise ValueError('Bluetooth request too large')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(8)
        try:
            stream.connect(SOCKET)
        except (FileNotFoundError, ConnectionRefusedError):
            # BlueZ/its agent may not start when the kernel has no controller.
            # A missing controller is a supported inventory result. Keep real
            # service failures visible when hardware exists, and never convert
            # a requested pairing/mutation into an apparent success.
            if op == 'status' and (DISABLED.exists() or not any(ADAPTERS.glob('hci[0-9]*'))):
                return dict(available=False, adapters=[], devices=[],
                            window=dict(active=False, mine=False, scanning=False, remaining=0),
                            prompt=None, operation=None)
            raise
        stream.sendall(payload)
        data = bytearray()
        while b'\n' not in data:
            chunk = stream.recv(8192)
            if not chunk or len(data) + len(chunk) > 131072:
                raise OSError('Invalid Bluetooth service response')
            data.extend(chunk)
    result = json.loads(data)
    if result.get('error'):
        kind = result.get('kind')
        raise {'permission': PermissionError, 'conflict': Conflict,
               'value': ValueError}.get(kind, OSError)(result['error'])
    return result['value']


def cancel_owner(owner):
    # Sign-out must still work if Bluetooth is unavailable. The agent also
    # expires an abandoned browser after 20 seconds, independently of HTTP.
    try:
        rpc('cancel', owner)
    except (OSError, ValueError):
        pass


def bonded(properties):
    return bool(properties.get('Paired') and properties.get('Bonded',properties.get('Paired')))


def input_device(properties):
    return bool(HID_UUIDS.intersection(str(v).lower() for v in properties.get('UUIDs', [])))


class Controller:
    def __init__(self, backend, clock=time.monotonic):
        self.backend, self.clock = backend, clock
        self.owner = ''
        self.deadline = self.heartbeat = 0
        self.adapter = self.selected = ''
        self.scanning = False
        self.prompt = None
        self.reply = None
        self.operation = None
        self.generation = 0

    def _owned(self, owner):
        if not owner or self.owner != owner:
            raise PermissionError('Pairing belongs to another browser session')

    def _device(self, identifier):
        if not re.fullmatch(r'hci\d+_[0-9A-F]{12}', identifier):
            raise ValueError('Invalid Bluetooth device')
        devices = self.backend.devices()
        if identifier not in devices:
            raise ValueError('Device is no longer available; scan again')
        return devices[identifier]

    def tick(self):
        if self.owner and (self.clock() >= self.deadline or self.clock() >= self.heartbeat):
            self.cancel(self.owner, message='Pairing window expired')
        if self.operation and self.operation['state']=='connecting':
            if self.operation.get('link_complete'):
                try:p=self._device(self.operation['device'])
                except ValueError:p={}
                if not bonded(p):
                    self.operation.update(state='failed',message='No saved keyboard bond was found; pair the device again',reason='bond_missing')
                    self.generation+=1
                elif p.get('Connected') and p.get('InputReady'):
                    self.operation.update(state='connected',message='Input device connected and ready')
            if self.operation['state']=='connecting' and self.clock()>=self.operation['until']:
                self.backend.disconnect(self.operation['device'])
                self.operation.update(state='failed',message='Keyboard input did not become ready; wake the device and reconnect',reason='input_not_ready')
                self.generation+=1
        return True

    def status(self, owner):
        self.tick()
        if self.owner == owner:
            self.heartbeat = self.clock() + HEARTBEAT_SECONDS
        adapters = self.backend.adapters()
        devices = self.backend.devices()
        rows = []
        for identifier, p in devices.items():
            # Keep existing non-input bonds visible only if they are inputs;
            # the input manager must not manage PAN/phone enrollment bonds.
            if p.get('Paired') and not input_device(p):
                continue
            rows.append(dict(id=identifier, name=str(p.get('Alias') or p.get('Name') or p['Address'])[:128],
                             address=str(p['Address']), adapter=p['adapter'],
                             paired=bool(p.get('Paired')), bonded=bool(p.get('Bonded', p.get('Paired'))),
                             connected=bool(p.get('Connected') and bonded(p) and p.get('InputReady')),
                             link_connected=bool(p.get('Connected')),input_ready=bool(p.get('InputReady')),trusted=bool(p.get('Trusted')),
                             input=input_device(p), icon=str(p.get('Icon', ''))[:64],
                             rssi=int(p['RSSI']) if 'RSSI' in p else None))
        rows.sort(key=lambda d: (not d['paired'], not d['input'], d['name'].casefold(), d['id']))
        mine = bool(self.owner and self.owner == owner)
        operation = dict(self.operation) if self.operation else None
        if operation:
            operation.pop('until', None)
            operation.pop('link_complete',None)
        return dict(available=bool(adapters), adapters=adapters, devices=rows[:100],
                    window=dict(active=bool(self.owner), mine=mine, scanning=self.scanning,
                                remaining=max(0, int(self.deadline-self.clock())) if mine else 0),
                    prompt=self.prompt if mine else None,
                    operation=operation if not self.owner or mine else None)

    def scan(self, owner, adapter):
        self.tick()
        if self.owner and self.owner != owner:
            raise Conflict('Bluetooth pairing is busy in another browser')
        if self.selected:
            raise Conflict('Finish or cancel the current pairing first')
        choices = {p['id']: p for p in self.backend.adapters()}
        if adapter not in choices or not choices[adapter]['powered']:
            raise ValueError('Select a powered Bluetooth adapter')
        self.cancel(owner)
        self.owner, self.adapter = owner, adapter
        self.deadline = self.clock() + WINDOW_SECONDS
        self.heartbeat = self.clock() + HEARTBEAT_SECONDS
        try:
            self.backend.start_scan(adapter)
            self.scanning = True
            self.operation = None
        except Exception:
            self.cancel(owner)
            raise
        return self.status(owner)

    def _stop_scan(self):
        if self.scanning:
            self.scanning = False
            self.backend.stop_scan(self.adapter)

    def cancel(self, owner, message='Pairing canceled'):
        if not self.owner:
            self.backend.end_bonding()
            return
        if owner != self.owner:
            return
        self.generation += 1
        selected = self.selected
        self.selected = ''
        if self.reply:
            callback, self.reply = self.reply, None
            callback(False, None)
        self.prompt = None
        self.owner, self.adapter, scan_adapter = '', '', self.adapter
        self.deadline = self.heartbeat = 0
        if self.scanning:
            self.scanning = False
            self.backend.stop_scan(scan_adapter)
        try:
            if selected:
                self.backend.cancel_pair(selected)
                self.operation = dict(device=selected, state='canceled', message=message)
        finally:
            self.backend.end_bonding()

    def pair(self, owner, identifier):
        self.tick()
        self._owned(owner)
        p = self._device(identifier)
        if p['adapter'] != self.adapter or p.get('Paired'):
            raise ValueError('Choose a new device on the scanning adapter')
        if self.selected or (self.operation and self.operation['state'] == 'connecting'):
            raise Conflict('A Bluetooth operation is already in progress')
        self._stop_scan()
        self.selected = identifier
        self.deadline = self.clock() + WINDOW_SECONDS
        self.heartbeat = self.clock() + HEARTBEAT_SECONDS
        self.generation += 1
        ticket = self.generation
        self.operation = dict(device=identifier, state='pairing', message='Waiting for the device…')

        def complete(error=None):
            self.tick()
            if ticket != self.generation or self.selected != identifier:
                return
            if error:
                # Error text may contain a PIN. Map only known D-Bus names
                # to useful explanations, never publish the backend text.
                name=error.get_dbus_name() if hasattr(error,'get_dbus_name') else ''
                reason,message={
                    'org.bluez.Error.AuthenticationFailed':('authentication_failed','Keyboard authentication failed; put it in pairing mode and enter the displayed code followed by Enter'),
                    'org.bluez.Error.AuthenticationRejected':('authentication_rejected','The keyboard rejected pairing; put it in pairing mode and retry'),
                    'org.bluez.Error.AuthenticationTimeout':('authentication_timeout','The keyboard did not finish authentication in time; put it in pairing mode and retry'),
                    'org.bluez.Error.AuthenticationCanceled':('authentication_canceled','Keyboard authentication was canceled; put it in pairing mode and retry'),
                    'org.bluez.Error.ConnectionAttemptFailed':('connection_attempt_failed','The sensor could not reach the keyboard; wake it nearby and put it in pairing mode'),
                }.get(name,('pairing_failed','Pairing failed; put the device in pairing mode and retry'))
                self.cancel(owner, message=message)
                self.operation.update(state='failed',reason=reason,message=message)
                return
            failure_reason = 'device_state_unavailable'
            failure_message = 'Device disappeared before pairing could be saved; scan and retry'
            try:
                p = self._device(identifier)
                if not p.get('Paired'):
                    failure_reason = 'pairing_not_confirmed'
                    failure_message = 'The sensor did not confirm pairing; put the keyboard in pairing mode and retry'
                    self.backend.forget(identifier)
                    raise ValueError('Pairing not confirmed')
                if not bonded(p):
                    failure_reason='bond_missing'
                    failure_message='The keyboard did not save a bond; put it in pairing mode and pair again'
                    self.backend.forget(identifier)
                    raise ValueError('Bond not confirmed')
                if not input_device(p):
                    failure_reason = 'input_services_missing'
                    failure_message = 'No keyboard or pointing-device service was found; this pairing was not saved'
                    self.backend.forget(identifier)
                    raise ValueError('Input service not found')
                # Pair was initiated here, and only its resolved HID identity
                # is trusted. Unsolicited requests never reach this point.
                failure_reason = 'trust_failed'
                failure_message = 'Could not remember the input-device pairing; scan and retry'
                self.backend.trust(identifier)
            except Exception:
                self.selected = ''
                self.cancel(owner)
                self.operation.update(state='failed', message=failure_message, reason=failure_reason)
                return
            self.selected = ''
            self.prompt = None
            self.reply = None
            self.cancel(owner)
            try:
                self.connect(owner, identifier)
            except Exception:
                self.operation.update(state='failed', message='Pairing saved; wake the device and reconnect')
        try:
            self.backend.pair(identifier, complete)
        except Exception:
            self.cancel(owner, message='Pairing could not start; scan and retry')
            self.operation['state'] = 'failed'
            raise
        return self.status(owner)

    def ask(self, identifier, kind, value=None, entered=0, reply=None):
        self.tick()
        if not self.owner or identifier != self.selected:
            raise PermissionError('Unrequested Bluetooth pairing refused')
        if self.reply:
            raise Conflict('A pairing prompt is already pending')
        if kind == 'display' and self.prompt and self.prompt['kind'] == kind and self.prompt['code'] == value:
            self.prompt['entered'] = int(entered)
            return
        self.reply = reply
        self.prompt = dict(id=secrets.token_hex(16), device=identifier, kind=kind,
                           code=value, entered=int(entered))

    def dismiss_prompt(self):
        # BlueZ Cancel dismisses its current Agent1 request. Displayed PINs
        # are dismissed after entry, before the outbound Pair reply arrives.
        # The Pair result, not this notification, decides success/failure.
        self.prompt=None;self.reply=None

    def answer(self, owner, prompt_id, accept, code=None):
        self.tick()
        self._owned(owner)
        if not self.prompt or self.prompt['id'] != prompt_id or not self.reply:
            raise ValueError('Pairing prompt expired; retry pairing')
        kind = self.prompt['kind']
        if accept and kind == 'passkey' and not re.fullmatch(r'[0-9]{6}', code or ''):
            raise ValueError('Enter the six-digit pairing code')
        if accept and kind == 'pin' and not re.fullmatch(r'[\x20-\x7e]{1,16}', code or ''):
            raise ValueError('Enter the device PIN, up to 16 characters')
        callback, self.reply = self.reply, None
        self.prompt = None
        callback(bool(accept), code)
        if not accept:
            self.cancel(owner)
        return self.status(owner)

    def connect(self, owner, identifier):
        self.tick()
        if self.owner or (self.operation and self.operation['state'] == 'connecting'):
            raise Conflict('Finish the current Bluetooth operation first')
        p = self._device(identifier)
        if not bonded(p) or not input_device(p):
            raise ValueError('Save a Bluetooth input-device bond first')
        self.generation += 1
        ticket = self.generation
        self.operation = dict(device=identifier, state='connecting', message='Connecting…', until=self.clock()+30)
        def complete(error=None):
            if ticket == self.generation:
                if error:self.operation.update(state='failed',message='Input connection failed; wake the device and reconnect',reason='input_connect_failed')
                else:
                    self.operation['link_complete']=True
                    self.tick()
        self.backend.connect(identifier, complete)
        return self.status(owner)

    def device_action(self, owner, identifier, action):
        self.tick()
        if self.owner or (self.operation and self.operation['state'] == 'connecting'):
            raise Conflict('Finish or cancel the current Bluetooth operation first')
        p = self._device(identifier)
        if not p.get('Paired') or not input_device(p):
            raise ValueError('Only paired input devices can be managed here')
        if action == 'disconnect':
            self.backend.disconnect(identifier)
        elif action == 'forget':
            self.backend.forget(identifier)
        else:
            raise ValueError('Unknown Bluetooth action')
        self.operation = dict(device=identifier, state=action+'ed', message='Disconnected' if action == 'disconnect' else 'Pairing removed')
        return self.status(owner)

    def dispatch(self, request):
        op, owner = request.get('op'), request.get('owner', '')
        if op == 'cancel_all':
            self.cancel(self.owner)
            return True
        if not re.fullmatch(r'[0-9a-f]{64}', owner):
            raise PermissionError('Owner browser session required')
        if op == 'status':
            return self.status(owner)
        if op == 'scan':
            return self.scan(owner, request.get('adapter', ''))
        if op == 'cancel':
            self.cancel(owner)
            return True
        if op == 'pair':
            return self.pair(owner, request.get('device', ''))
        if op == 'answer':
            return self.answer(owner, request.get('prompt', ''), request.get('accept') is True, request.get('code'))
        if op == 'connect':
            return self.connect(owner, request.get('device', ''))
        if op in ('disconnect', 'forget'):
            return self.device_action(owner, request.get('device', ''), op)
        raise ValueError('Unknown Bluetooth operation')

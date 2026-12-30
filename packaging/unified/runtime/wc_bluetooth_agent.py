#!/usr/bin/python3
"""BlueZ pairing wizard, kept separate from the HTTP worker's lifetime.

All D-Bus calls and controller state live on one GLib thread. Socket handlers
schedule bounded requests there; deferred Agent1 replies leave it responsive.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import struct
import sys
import time
import threading

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from wc_bluetooth import Controller, Conflict, HID_UUIDS, SOCKET, WINDOW_SECONDS

AGENT_PATH = '/com/wlancommander/InputAgent'
PROPS = 'org.freedesktop.DBus.Properties'
ADAPTER = 'org.bluez.Adapter1'
DEVICE = 'org.bluez.Device1'

LEASE = Path('/run/wc-bluetooth/bonding.json')
ADAPTERS = Path('/sys/class/bluetooth')
DISABLED = Path('/data/settings/bluetooth-disabled')


def bluetooth_available():
    return not DISABLED.exists() and any(
        re.fullmatch(r'hci\d+', p.name) for p in ADAPTERS.glob('hci*')
    )

def cleanup_bonding(bus=None,finish=True):
    if not LEASE.exists():return
    value=json.loads(LEASE.read_text())
    adapter=value['adapter'];timeout=value['timeout']
    if not re.fullmatch(r'hci\d+',adapter) or type(timeout) is not int or not 0<=timeout<=0xffffffff:
        raise ValueError('Invalid bonding lease')
    own=bus is None;bus=bus or dbus.SystemBus(private=True)
    try:
        props=dbus.Interface(bus.get_object('org.bluez','/org/bluez/'+adapter,introspect=False),PROPS)
        if finish:
            # Restoring the preceding default agent can queue a bonding update.
            time.sleep(.15)
        props.Set(ADAPTER,'Pairable',dbus.Boolean(False),signature='ssv',timeout=3)
        if finish:
            time.sleep(.1)
            if props.Get(ADAPTER,'Pairable',timeout=3):
                props.Set(ADAPTER,'Pairable',dbus.Boolean(False),signature='ssv',timeout=3)
            props.Set(ADAPTER,'PairableTimeout',dbus.UInt32(timeout),signature='ssv',timeout=3)
            LEASE.unlink(missing_ok=True)
    finally:
        if own:bus.close()

def input_addresses(root=Path('/sys/class/input')):
    # Metadata only: never open an event device or read typed keys.
    found=set()
    for event in root.glob('event*'):
        try:value=(event/'device/uniq').read_text().strip().upper().replace(':','')
        except OSError:continue
        if re.fullmatch(r'[0-9A-F]{12}',value):found.add(value)
    return found


class Backend:
    def __init__(self, bus):
        self.bus = bus
        self.pair_bus=None;self.pair_agent=None;self.controller=None

    def interface(self, path, name):
        return dbus.Interface(self.bus.get_object('org.bluez', path, introspect=False), name)

    def objects(self):
        return self.interface('/', 'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=3)

    def adapters(self):
        return [dict(id=str(path).rsplit('/', 1)[-1], name=str(p.get('Alias', p['Address'])),
                     address=str(p['Address']), powered=bool(p.get('Powered')),
                     discovering=bool(p.get('Discovering')))
                for path, interfaces in self.objects().items()
                if (p := interfaces.get(ADAPTER)) is not None]

    def devices(self):
        ready=input_addresses()
        return {str(p['Adapter']).rsplit('/', 1)[-1]+'_'+str(p['Address']).replace(':','').upper():
                dict(p, path=str(path), adapter=str(p['Adapter']).rsplit('/', 1)[-1],InputReady=str(p['Address']).replace(':','').upper() in ready)
                for path, interfaces in self.objects().items()
                if (p := interfaces.get(DEVICE)) is not None}

    def identifier(self, path):
        for identifier, p in self.devices().items():
            if p['path'] == str(path):
                return identifier
        raise PermissionError('Unknown Bluetooth device')

    def path(self, identifier):
        return self.devices()[identifier]['path']

    def start_scan(self, adapter):
        if not re.fullmatch(r'hci\d+', adapter):
            raise ValueError('Invalid Bluetooth adapter')
        iface = self.interface('/org/bluez/'+adapter, ADAPTER)
        iface.SetDiscoveryFilter(dbus.Dictionary({'Transport': 'auto', 'DuplicateData': dbus.Boolean(False)}, signature='sv'), timeout=3)
        iface.StartDiscovery(timeout=3)

    def stop_scan(self, adapter):
        try:
            self.interface('/org/bluez/'+adapter, ADAPTER).StopDiscovery(timeout=3)
        except dbus.DBusException:
            pass  # BlueZ releases discovery on bus loss as well.

    def begin_bonding(self,adapter):
        if self.pair_bus or LEASE.exists():raise Conflict('A bonding window is already active')
        props=self.interface('/org/bluez/'+adapter,PROPS)
        if props.Get(ADAPTER,'Pairable',timeout=3):
            raise Conflict('Finish the other Bluetooth pairing window first')
        old_timeout=int(props.Get(ADAPTER,'PairableTimeout',timeout=3))
        self.pair_bus=dbus.SystemBus(private=True)
        # This connection is deliberately closed after every attempt. D-Bus's
        # default disconnect policy otherwise exits the whole GLib process.
        self.pair_bus.set_exit_on_disconnect(False)
        try:
            self.pair_agent=Agent(self.pair_bus,self.controller)
            manager=dbus.Interface(self.pair_bus.get_object('org.bluez','/org/bluez',introspect=False),'org.bluez.AgentManager1')
            manager.RegisterAgent(dbus.ObjectPath(AGENT_PATH),'KeyboardDisplay',timeout=3)
            # During this lease, reject every peer except the owner's selection.
            # Closing this private bus restores BlueZ's preceding default agent.
            LEASE.write_text(json.dumps(dict(adapter=adapter,timeout=old_timeout)))
            LEASE.chmod(0o600)
            props.Set(ADAPTER,'PairableTimeout',dbus.UInt32(WINDOW_SECONDS),signature='ssv',timeout=3)
            manager.RequestDefaultAgent(dbus.ObjectPath(AGENT_PATH),timeout=3)
            props.Set(ADAPTER,'Pairable',dbus.Boolean(True),signature='ssv',timeout=3)
        except Exception:
            self.end_bonding();raise

    def end_bonding(self):
        # If restoration fails, retain the rejecting guard until cleanup can
        # retry; never hand an open pairing window to the legacy default agent.
        cleanup_bonding(self.bus,finish=False)
        if self.pair_bus:
            self.pair_agent.retiring=True
            manager=dbus.Interface(self.pair_bus.get_object('org.bluez','/org/bluez',introspect=False),'org.bluez.AgentManager1')
            manager.UnregisterAgent(dbus.ObjectPath(AGENT_PATH),timeout=3)
        cleanup_bonding(self.bus)
        if self.pair_bus:self.pair_bus.close()
        self.pair_bus=None;self.pair_agent=None

    def pair(self, identifier, complete):
        p=self.devices()[identifier]
        self.begin_bonding(p['adapter'])
        iface=dbus.Interface(self.pair_bus.get_object('org.bluez',p['path'],introspect=False),DEVICE)
        iface.Pair(reply_handler=lambda: complete(),error_handler=lambda error: complete(error),timeout=125)

    def cancel_pair(self, identifier):
        try:
            dbus.Interface((self.pair_bus or self.bus).get_object('org.bluez',self.path(identifier),introspect=False),DEVICE).CancelPairing(reply_handler=lambda: None,
                                                                    error_handler=lambda error: None, timeout=3)
        except (dbus.DBusException, KeyError):
            pass

    def trust(self, identifier):
        # Proxies deliberately skip introspection; Properties.Set requires a
        # variant (ssv), not an inferred boolean argument (ssb).
        self.interface(self.path(identifier), PROPS).Set(DEVICE, 'Trusted', dbus.Boolean(True), signature='ssv', timeout=3)

    def connect(self, identifier, complete):
        self.interface(self.path(identifier), DEVICE).Connect(reply_handler=lambda: complete(),
                error_handler=lambda error: complete(error), timeout=30)

    def disconnect(self, identifier):
        self.interface(self.path(identifier), DEVICE).Disconnect(reply_handler=lambda: None,
                error_handler=lambda error: None, timeout=3)

    def forget(self, identifier):
        p = self.devices()[identifier]
        self.interface('/org/bluez/'+p['adapter'], ADAPTER).RemoveDevice(dbus.ObjectPath(p['path']), timeout=3)


class Rejected(dbus.DBusException):
    _dbus_error_name = 'org.bluez.Error.Rejected'


class Agent(dbus.service.Object):
    def __init__(self, bus, controller):
        super().__init__(bus, AGENT_PATH)
        self.bus, self.controller = bus, controller
        self.retiring=False

    def check(self, sender, device=None):
        if sender != self.bus.get_name_owner('org.bluez'):
            raise Rejected('Only BlueZ may invoke the pairing agent')
        if device is not None:
            identifier = self.controller.backend.identifier(device)
            self.controller.tick()
            if not self.controller.owner or identifier != self.controller.selected:
                raise Rejected('Unrequested pairing refused')
            return identifier

    def ask(self, device, sender, kind, value=None, entered=0, ok=None, error=None):
        try:
            identifier = self.check(sender, device)
            def reply(accept, code):
                if not accept:
                    error(Rejected('Owner rejected pairing'))
                elif kind == 'passkey':
                    ok(dbus.UInt32(int(code)))
                elif kind == 'pin':
                    ok(dbus.String(code))
                else:
                    ok()
            self.controller.ask(identifier, kind, value, entered, reply if ok else None)
        except (PermissionError, ValueError) as exc:
            if error:
                error(Rejected(str(exc)))
            else:
                raise Rejected(str(exc)) from exc

    @dbus.service.method('org.bluez.Agent1', in_signature='', out_signature='', sender_keyword='sender')
    def Release(self, sender=None):
        self.check(sender)
        if not self.retiring:self.controller.cancel(self.controller.owner)

    @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='s', async_callbacks=('ok','error'), sender_keyword='sender')
    def RequestPinCode(self, device, ok, error, sender=None):
        self.ask(device, sender, 'pin', ok=ok, error=error)

    @dbus.service.method('org.bluez.Agent1', in_signature='os', out_signature='', sender_keyword='sender')
    def DisplayPinCode(self, device, pincode, sender=None):
        self.ask(device, sender, 'display', str(pincode))

    @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='u', async_callbacks=('ok','error'), sender_keyword='sender')
    def RequestPasskey(self, device, ok, error, sender=None):
        self.ask(device, sender, 'passkey', ok=ok, error=error)

    @dbus.service.method('org.bluez.Agent1', in_signature='ouq', out_signature='', sender_keyword='sender')
    def DisplayPasskey(self, device, passkey, entered, sender=None):
        self.ask(device, sender, 'display', f'{int(passkey):06d}', int(entered))

    @dbus.service.method('org.bluez.Agent1', in_signature='ou', out_signature='', async_callbacks=('ok','error'), sender_keyword='sender')
    def RequestConfirmation(self, device, passkey, ok, error, sender=None):
        self.ask(device, sender, 'confirm', f'{int(passkey):06d}', ok=ok, error=error)

    @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='', async_callbacks=('ok','error'), sender_keyword='sender')
    def RequestAuthorization(self, device, ok, error, sender=None):
        self.ask(device, sender, 'authorize', ok=ok, error=error)

    @dbus.service.method('org.bluez.Agent1', in_signature='os', out_signature='', sender_keyword='sender')
    def AuthorizeService(self, device, uuid, sender=None):
        self.check(sender, device)
        if str(uuid).lower() not in HID_UUIDS:
            raise Rejected('Only Bluetooth input profiles are authorized')

    @dbus.service.method('org.bluez.Agent1', in_signature='', out_signature='', sender_keyword='sender')
    def Cancel(self, sender=None):
        self.check(sender)
        self.controller.dismiss_prompt()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    slots = threading.BoundedSemaphore(8)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        _, uid, _ = struct.unpack('3i', self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != 0:
            return
        try:
            raw = self.rfile.readline(4097)
            if len(raw) > 4096 or not raw.endswith(b'\n'):
                raise ValueError('Invalid Bluetooth request')
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError('Invalid Bluetooth request')
            future = concurrent.futures.Future()
            def dispatch():
                if not future.set_running_or_notify_cancel():
                    return False
                try:
                    future.set_result(self.server.controller.dispatch(request))
                except Exception as exc:
                    future.set_exception(exc)
                return False
            GLib.idle_add(dispatch)
            try:
                value = future.result(timeout=6)
            except concurrent.futures.TimeoutError:
                future.cancel()
                raise OSError('Bluetooth request timed out')
            result = dict(value=value)
        except Exception as exc:
            kind = ('permission' if isinstance(exc, PermissionError) else 'conflict' if isinstance(exc, Conflict)
                    else 'value' if isinstance(exc, ValueError) else 'unavailable')
            result = dict(error=str(exc) if kind != 'unavailable' else 'Bluetooth service unavailable', kind=kind)
        try:
            self.wfile.write(json.dumps(result).encode()+b'\n')
        except OSError:
            pass


def main():
    assert os.geteuid() == 0
    if not bluetooth_available():
        return
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus(private=True)
    if not bus.name_has_owner('org.bluez'):
        bus.close()
        if not bluetooth_available():
            return
        sys.exit(1)
    controller = Controller(Backend(bus))
    controller.backend.controller=controller
    agent = Agent(bus, controller)
    manager = dbus.Interface(bus.get_object('org.bluez', '/org/bluez'), 'org.bluez.AgentManager1')
    # Baseline agent is application-specific. The selected device gets a
    # separate guarded default agent only during its bounded bonding lease.
    manager.RegisterAgent(AGENT_PATH, 'KeyboardDisplay', timeout=3)
    path = Path(SOCKET)
    path.unlink(missing_ok=True)
    server = Server(str(path), Handler)
    path.chmod(0o600)
    server.controller = controller
    threading.Thread(target=server.serve_forever, daemon=True).start()
    loop = GLib.MainLoop()
    bluez_lost = [False]
    def stop(*_):
        controller.cancel(controller.owner)
        loop.quit()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Exit non-zero on BlueZ loss only when an enabled adapter still exists.
    def owner_changed(name, old, new):
        if name == 'org.bluez' and old and old != new:
            bluez_lost[0] = True
            stop()
    bus.add_signal_receiver(owner_changed, dbus_interface='org.freedesktop.DBus', signal_name='NameOwnerChanged', arg0='org.bluez')
    GLib.timeout_add_seconds(1, controller.tick)
    try:
        loop.run()
    finally:
        server.shutdown()
        server.server_close()
        path.unlink(missing_ok=True)
        agent.remove_from_connection()
        bus.close()
    if bluez_lost[0] and bluetooth_available():
        sys.exit(1)


if __name__ == '__main__':
    if '--cleanup-bonding' in sys.argv:cleanup_bonding()
    else:main()

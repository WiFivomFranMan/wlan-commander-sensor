"""Preserve legacy WebSocket messages while enforcing shared radio ownership."""
import asyncio
import json
from pathlib import Path
import re

from fastapi import WebSocketDisconnect, WebSocketException

import wc_resources

# As in wlanpi-core itself since 2.1.13, so that apps made for it work here too.
AUTH_CLOSE_CODE = 4401
AUTH_SECONDS = 10


def radio(interface):
    if not isinstance(interface, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', interface):
        raise ValueError('invalid capture interface')
    path = Path('/sys/class/net') / interface / 'phy80211'
    if not path.exists():
        raise ValueError('capture interface has no physical radio')
    resource = path.resolve().name
    if not re.fullmatch(r'phy[0-9]+', resource):
        raise ValueError('invalid physical radio')
    return resource


async def checked(websocket, token):
    """What the token belongs to, or None. The same token the other core routes ask for."""
    try:
        result = await websocket.app.state.token_manager.verify_token(token)
        return result if result.is_valid is True else None
    except Exception:  # whatever is wrong with the token or its store, there is no capture without one
        return None


async def first_message(manager, websocket):
    """wlanpi-core's own way: the first message is {"command": "auth", "token": ...}. Returns (code, text) of a refusal."""
    if 'token' in websocket.query_params:
        return 'AUTH_TOKEN_IN_URL', 'A token in the address is logged; send it as the first message instead.'
    try:
        message = json.loads(await asyncio.wait_for(websocket.receive_text(), AUTH_SECONDS))
    except asyncio.TimeoutError:
        return 'AUTH_TIMEOUT', 'No auth message received in time.'
    except (ValueError, KeyError, TypeError):           # not JSON, or not text
        message = None
    if not isinstance(message, dict) or message.get('command') != 'auth':
        return 'AUTH_REQUIRED', 'Authenticate first: {"command": "auth", "token": ...}.'
    token = message.get('token')
    result = await checked(websocket, token) if isinstance(token, str) and token else None
    if result is None:
        return 'AUTH_FAILED', 'Token verification failed.'
    device = getattr(result, 'device_id', None) or (getattr(result, 'payload', None) or {}).get('did')
    await manager.send_event(websocket, 'status', 'AUTH_OK', {'did': device})
    return None


def capture_args(manager, websocket, args):
    lease = manager._wc_leases[websocket]
    wc_resources.call(dict(op='validate', token=lease['token'], resources=lease['resources']))
    prefix = ['/usr/local/sbin/wc-tools', 'run', '--token', lease['token']]
    for resource in lease['resources']:
        prefix += ['--resource', resource]
    return prefix + ['--', *args]


def reserved_manager(base):
    class ReservedManager(base):
        def __init__(self):
            super().__init__()
            self._wc_leases = {}
            self._wc_interfaces = {}
            self._wc_locks = {}

        async def connect(self, websocket):
            # This version of core accepts anyone here, and it runs as root on every network.
            header = websocket.headers.get('authorization')
            if header is not None:
                scheme, _, token = header.partition(' ')
                if scheme.lower() != 'bearer' or not token.strip() or not await checked(websocket, token.strip()):
                    raise WebSocketException(code=1008, reason='Bearer token required')
                await super().connect(websocket)
                return
            await super().connect(websocket)
            refused = 'AUTH_REQUIRED', 'The connection ended before it was authenticated.'
            try:
                refused = await first_message(self, websocket)
                if refused:
                    await self.send_message_event(websocket, 'error', *refused)
            except WebSocketDisconnect:
                pass
            finally:
                if refused:
                    await self.disconnect(websocket)
            if refused:
                raise WebSocketException(code=AUTH_CLOSE_CODE, reason=refused[0])

        async def start_streaming(self, websocket, interfaces, pcap_filter):
            lock = self._wc_locks.setdefault(websocket, asyncio.Lock())
            async with lock:
                if websocket in self._wc_leases:
                    await self.send_message_event(websocket, 'error', 'RESOURCE_BUSY', 'This client already owns a capture; stop it first')
                    return
                try:
                    if not isinstance(interfaces, list) or not interfaces:
                        raise ValueError('at least one capture interface is required')
                    radios = {interface: radio(interface) for interface in interfaces}
                    resources = sorted(set(radios.values()))
                    lease = wc_resources.call(dict(op='acquire', resources=resources, owner='Core API capture'))
                except (OSError, ValueError) as error:
                    await self.send_message_event(websocket, 'error', 'RESOURCE_BUSY' if isinstance(error, wc_resources.BusyError) else 'CAPTURE_START_FAILED', str(error))
                    return
                lease.update(resources=resources, interfaces=radios)
                self._wc_leases[websocket] = lease
                self._wc_interfaces.update({interface: lease for interface in radios})
                try:
                    await super().start_streaming(websocket, interfaces, pcap_filter)
                    client = self.clients.get(websocket, {})
                    if client.get('proc') is None:
                        self._wc_release(websocket)
                    elif client.get('task'):
                        token = lease['token']
                        async def ended():
                            current = self._wc_leases.get(websocket)
                            if current and current['token'] == token:
                                await self.stop_streaming(websocket)
                        client['task'].add_done_callback(lambda _: asyncio.create_task(ended()))
                except BaseException:
                    try:
                        await super().stop_streaming(websocket)
                    finally:
                        self._wc_release(websocket)
                    raise

        def _wc_release(self, websocket):
            lease = self._wc_leases.pop(websocket, None)
            if lease:
                for interface in lease['interfaces']:
                    if self._wc_interfaces.get(interface) is lease:
                        del self._wc_interfaces[interface]
                # A surviving worker keeps ownership: release refuses live attached PIDs.
                try:
                    wc_resources.call(dict(op='release', token=lease['token']))
                except (OSError, ValueError):
                    pass

        async def stop_streaming(self, websocket):
            lock = self._wc_locks.setdefault(websocket, asyncio.Lock())
            async with lock:
                try:
                    await super().stop_streaming(websocket)
                finally:
                    self._wc_release(websocket)

        async def disconnect(self, websocket):
            try:
                await super().disconnect(websocket)
            finally:
                self._wc_locks.pop(websocket, None)

        async def _set_channel(self, iface, freq, width):
            lease = self._wc_interfaces.get(iface)
            if not lease:
                return False
            resource = lease['interfaces'][iface]
            command = ['/usr/local/sbin/wc-tools', 'guard', '--token', lease['token'],
                       '--resource', resource, '--', '/usr/sbin/iw', 'dev', iface, 'set', 'freq', str(freq), str(width)]
            if width >= 40:
                command.append(str(self._center_frequency(freq, width)))
            process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.DEVNULL,
                                                           stderr=asyncio.subprocess.DEVNULL)
            await process.wait()
            return process.returncode == 0
    return ReservedManager

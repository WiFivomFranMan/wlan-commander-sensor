"""One process-lifetime resource registry for panel, API and SSH operations.

Only root can connect to the socket. Tokens authorize subsequent SSH channels;
status responses deliberately omit them. Pending reservations expire, attached
reservations live exactly as long as the owning process (including exec()).
"""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import time

SOCKET = '/run/wc-tools/control.sock'
PENDING_SECONDS = 60
# Setting the clock ('clock') waits for everything that writes down times, as maintenance does. These write none
# and can run for as long as the sensor is on: with one of them the clock was never set.
TIMELESS = {'iperf3', 'xfr', 'network-mode'}


class BusyError(ValueError):
    pass


class ReleaseError(BusyError):
    """The work under a reservation finished, but the reservation could not be given back."""


def process_identity(pid, proc=Path('/proc')):
    try:
        stat = (proc / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
        return None if stat[0] == 'Z' else stat[19]
    except (OSError, IndexError):
        return None


def descendant(pid, ancestor, proc=Path('/proc')):
    if not isinstance(pid, int):
        return False
    for _ in range(64):
        if pid == ancestor:
            return True
        if pid <= 1:
            return False
        try:
            fields = (proc / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
            pid = int(fields[1])
        except (OSError, IndexError, ValueError):
            return False
    return False


def resources(values):
    if not isinstance(values, list) or not values or len(values) > 32:
        raise ValueError('a bounded resource list is required')
    if any(not isinstance(v, str) or not re.fullmatch(r'phy[0-9]+|network|maintenance|clock|tool-profiler|tool-kismet|tool-scanner|tool-capture|tool-iperf3|tool-xfr|tool-radius|usb-wipry|usb-nxt2000|usb-c5-[0-9a-f]{12}', v) for v in values):
        raise ValueError('unknown resource')
    return sorted(set(values))


def legacy_packet_owners(requested, sysfs=Path('/sys/class/net'), proc=Path('/proc'),
                         marker=Path('/run/wc-board/management-driver')):
    """Recognize captures started by older SSH clients without a reservation."""
    # The management radio (Cubie A7Z) is never a capture resource, and its DHCP
    # client's packet socket would otherwise refuse every maintenance job.
    try:
        management = marker.read_text().strip()
    except FileNotFoundError:
        management = ''
    indices = set()
    for interface in sysfs.iterdir():
        if management and (interface / 'device/driver').resolve().name == management:
            continue
        phy = interface / 'phy80211'
        if phy.exists() and (phy.resolve().name in requested or {'maintenance', 'clock'}.intersection(requested)):
            indices.add((interface / 'ifindex').read_text().strip())
    if not indices:
        return []
    inodes = set()
    try:
        for line in (proc / 'net/packet').read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 9 and fields[4] in indices:
                inodes.add('socket:[' + fields[8] + ']')
    except FileNotFoundError:
        return []
    owners = []
    for process in proc.glob('[0-9]*'):
        try:
            # LLDP's inventory sockets do not own radio configuration. Match the
            # executable, not comm: a capture renamed 'lldpd' is still protected.
            if os.readlink(process / 'exe') in ('/usr/sbin/lldpd', '/usr/bin/lldpd', *(['/usr/sbin/hostapd'] if 'clock' in requested else [])):
                continue
            if any(os.readlink(fd) in inodes for fd in (process / 'fd').iterdir()):
                owners.append({'owner': (process / 'comm').read_text().strip(), 'pid': int(process.name)})
        except (FileNotFoundError, ProcessLookupError):
            continue
    return owners


def require_board():
    if (Path('/run/wc-board/error').exists() or
            Path('/run/wc-board/board').read_text().strip() == 'unknown'):
        raise ValueError('hardware profile is not verified')


class Registry:
    def __init__(self, clock=time.monotonic, identity=process_identity, external=legacy_packet_owners, state=None, profile=require_board):
        self.profile = profile
        self.state = Path(state) if state else None
        self.leases = json.loads(self.state.read_text()) if self.state and self.state.exists() else {}
        self.clock, self.identity, self.external = clock, identity, external

    def save(self):
        if self.state:
            temp = self.state.with_suffix('.new')
            with temp.open('w') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(self.leases, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.state)

    def prune(self):
        for token, lease in list(self.leases.items()):
            lease['guards'] = {pid: identity for pid, identity in lease.get('guards', {}).items()
                               if self.identity(int(pid)) == identity}
            if lease['pid'] is None:
                expired = self.clock() >= lease['deadline'] and not lease['guards']
            else:
                expired = self.identity(lease['pid']) != lease['process_identity'] and not lease['guards']
            if expired:
                del self.leases[token]

    def status(self):
        self.prune()
        return [{k: v for k, v in lease.items() if k in ('owner', 'resources', 'pid', 'job')}
                for lease in self.leases.values()]

    def get(self, token):
        self.prune()
        if not isinstance(token, str) or token not in self.leases:
            raise ValueError('reservation expired or unknown; acquire before changing radio state')
        return self.leases[token]

    def acquire(self, requested, owner, job=None):
        requested = resources(requested)
        if not isinstance(owner, str) or not owner.strip() or len(owner) > 120:
            raise ValueError('invalid resource owner')
        if job is not None and (not isinstance(job, str) or not re.fullmatch(r'[a-z0-9-]{1,64}', job)):
            raise ValueError('invalid job identifier')
        self.prune()
        exclusive = {'maintenance', 'clock'}
        for lease in self.leases.values():
            if 'clock' in requested and lease['job'] in TIMELESS and 'maintenance' not in lease['resources']:
                continue
            if (exclusive.intersection(requested) or exclusive.intersection(lease['resources']) or
                    set(requested).intersection(lease['resources'])):
                raise BusyError('Busy: ' + lease['owner'] + '; stop that job first')
        owners = self.external(requested)
        if owners:
            raise BusyError('Busy: ' + owners[0]['owner'] + '; stop that job first')
        token = secrets.token_hex(32)
        self.leases[token] = dict(owner=owner, resources=requested, job=job, pid=None,
                                 process_identity=None, guards={}, deadline=self.clock() + PENDING_SECONDS)
        return {'token': token, 'resources': list(requested), 'expires_in': PENDING_SECONDS}

    def validate(self, token, requested):
        lease = self.get(token)
        if not set(resources(requested)).issubset(lease['resources']):
            raise ValueError('reservation does not cover these resources')
        if lease['pid'] is None:
            lease['deadline'] = self.clock() + PENDING_SECONDS
        return {'owner': lease['owner'], 'resources': lease['resources']}

    def attach(self, token, pid):
        lease = self.get(token)
        if lease['pid'] is not None:
            raise BusyError('reservation is already attached to a running job')
        identity = self.identity(pid)
        if identity is None:
            raise ValueError('owning process disappeared')
        lease.update(pid=pid, process_identity=identity)
        return {'attached': True}

    def guard(self, token, requested, pid):
        result = self.validate(token, requested)
        identity = self.identity(pid)
        if identity is None:
            raise ValueError('guard process disappeared')
        self.leases[token]['guards'][str(pid)] = identity
        return result

    def release(self, token):
        self.prune()
        if token not in self.leases:
            return {'released': True}
        lease = self.leases[token]
        if lease['pid'] is not None or lease['guards']:
            raise BusyError('Stop the owning process before releasing its radio')
        del self.leases[token]
        return {'released': True}

    def resize(self, token, requested, pid):
        """Atomically reserve a mode transition's union of old and new resources."""
        lease = self.get(token)
        requested = resources(requested)
        if lease['pid'] != pid or lease['process_identity'] != self.identity(pid):
            raise ValueError('only the attached owner may change its reservation')
        for other_token, other in self.leases.items():
            if other_token != token and ('maintenance' in requested or 'maintenance' in other['resources'] or
                                          set(requested).intersection(other['resources'])):
                raise BusyError('Busy: ' + other['owner'] + '; stop that job first')
        added = sorted(set(requested) - set(lease['resources']))
        external = self.external(added) if added else []
        external = [owner for owner in external if not descendant(owner.get('pid'), pid)]
        if external:
            raise BusyError('Busy: ' + external[0]['owner'] + '; stop that job first')
        lease['resources'] = requested
        return {'resources': requested}

    def finish(self, token, pid):
        """A controller releases only its own reservation after completing cleanup."""
        lease = self.get(token)
        if lease['pid'] != pid or lease['process_identity'] != self.identity(pid) or lease['guards']:
            raise ValueError('only the attached owner may finish its idle reservation')
        del self.leases[token]
        return {'released': True}

    def dispatch(self, request, pid):
        op = request.get('op')
        if op == 'status':
            return self.status()
        if op == 'acquire':
            # Board setup explicitly records errors while leaving management up.
            self.profile()
            return self.acquire(request.get('resources'), request.get('owner'), request.get('job'))
        if op == 'validate':
            return self.validate(request.get('token'), request.get('resources'))
        if op == 'attach':
            return self.attach(request.get('token'), pid)
        if op == 'guard':
            return self.guard(request.get('token'), request.get('resources'), pid)
        if op == 'resize':
            return self.resize(request.get('token'), request.get('resources'), pid)
        if op == 'finish':
            return self.finish(request.get('token'), pid)
        if op == 'release':
            return self.release(request.get('token'))
        raise ValueError('unknown resource operation')


def call(request, path=SOCKET, timeout=10):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(path)
        client.sendall(json.dumps(request).encode() + b'\n')
        response = client.makefile('rb').readline(16385)
    if len(response) > 16384:
        raise ValueError('oversized control response')
    value = json.loads(response)
    if not value['ok']:
        exception = BusyError if value.get('status') == 409 else ValueError
        raise exception(value['error'])
    return value['result']


@contextmanager
def attached(token, path=SOCKET):
    """Own an acquired reservation for the life of this block, then give it back.

    Attached, the reservation lives as long as this process, so it never expires
    under a long operation. Giving it back is `finish`: `release` refuses any
    reservation whose owning process is alive, and this one's is the caller.
    `release` after `attach` raised BusyError on every success, and left the
    reservation held until the caller exited; in the portal, that is until the
    portal restarts. When the block raised, its error is the one reported.
    """
    try:
        call(dict(op='attach', token=token), path=path)
    except BaseException:
        call(dict(op='release', token=token), path=path)
        raise
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        try:
            call(dict(op='finish', token=token), path=path)
        except (ValueError, OSError) as error:
            if succeeded:
                raise ReleaseError(str(error)) from error


async def serve(path=SOCKET, registry=None):
    registry = registry or Registry(state=Path(path).with_name('leases.json'))

    async def handle(reader, writer):
        try:
            peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            pid, uid, _ = struct.unpack('3i', peer)
            if uid != 0:
                raise ValueError('root control client required')
            raw = await asyncio.wait_for(reader.readline(), 5)
            if not raw.endswith(b'\n') or len(raw) > 16384:
                raise ValueError('invalid control request')
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError('control request must be an object')
            # No await between conflict checking and reservation: acquisition is atomic.
            result = registry.dispatch(request, pid)
            registry.save()
            response = {'ok': True, 'result': result}
        except (ValueError, OSError, asyncio.TimeoutError) as error:
            response = {'ok': False, 'status': 409 if isinstance(error, BusyError) else 400,
                        'error': str(error)}
        writer.write(json.dumps(response).encode() + b'\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path=path, limit=16384)
    target.chmod(0o600)
    async with server:
        await server.serve_forever()

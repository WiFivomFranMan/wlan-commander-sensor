"""C5 USB identity, shared locks and finite RF plans. No automatic firmware writes."""
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import time

import wc_c5_sdr as sdr
import wc_resources
import wc_rf_approval

CHANNELS = {'24': list(range(1, 12)), '5': [36, 40, 44, 48, 149, 153, 157, 161, 165]}
OPERATOR_SECONDS = 8
MAX_RUN_MS = 600000


def board_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', value):
        raise ValueError('Select an identified C5 board')
    return value.lower()


def resource(value):
    return 'usb-c5-' + board_id(value).replace(':', '')


def validate_frame(value, band, selected):
    """Require every planned tile once, from the selected board and time window."""
    centers = sdr.tile_centers('24' if band == '2' else '5')
    boards = sorted(selected)[:len(centers)]
    expected = {(b, c) for b, shard in zip(boards, sdr.assignments(centers, len(boards))) for c in shard}
    tiles = value.get('tiles')
    timestamp = value.get('timestamp_ms')
    sweep = value.get('sweep_ms')
    if (value.get('board_count') != len(boards) or not isinstance(tiles, list) or len(tiles) != len(expected)
        or type(timestamp) is not int or type(sweep) not in (int, float) or not math.isfinite(sweep) or sweep <= 0):
        raise ValueError('C5 tile coverage does not match selected boards')
    observed = []
    for tile in tiles:
        if not isinstance(tile, dict):
            raise ValueError('Invalid C5 tile')
        observed.append((tile.get('board'), tile.get('center_mhz')))
        start, end = tile.get('start_ms'), tile.get('end_ms')
        indices, gains = tile.get('sample_indices'), tile.get('gain_indices')
        count = tile.get('snapshot_frames')
        if (type(start) is not int or type(end) is not int or not 0 < start <= end <= timestamp
            or type(count) is not int or not 1 <= count <= 64 or not isinstance(indices, list) or len(indices) != count
            or any(type(i) is not int or i < 0 for i in indices) or any(a >= b for a,b in zip(indices, indices[1:]))
            or not isinstance(gains, list) or gains != [40]):
            raise ValueError('Invalid C5 snapshot timing, count or gain')
    try:
        valid = len(set(observed)) == len(expected) and set(observed) == expected
    except TypeError:
        valid = False
    if not valid:
        raise ValueError('C5 tile identities or frequencies differ from the plan')


def plan(request):
    """Validate again in the worker, independently of HTTP and browser forms."""
    if not isinstance(request, dict):
        raise ValueError('RF settings must be an object')
    common = {'board', 'mode', 'waveform', 'backoff_qdb', 'request_id'}
    # Pure plan validation remains usable for older saved results. Live start gates are stricter.
    if 'shielding_ack' in request:
        if request['shielding_ack'] is not True: raise PermissionError('RF shielding acknowledgement is required')
        common.add('shielding_ack')
    fields = {'single': {'channel', 'duration_ms'}, 'traverse': {'band', 'speed'},
              'pulse': {'channel', 'on_ms', 'off_ms', 'count'}}
    mode = request.get('mode')
    if mode not in fields or set(request) != common | fields[mode]:
        raise ValueError('Select single, traverse or pulse with its finite settings')
    board_id(request['board'])
    if not isinstance(request['request_id'], str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', request['request_id']):
        raise ValueError('A bounded request ID is required')
    if request['waveform'] not in ('PACKET', 'CW'):
        raise ValueError('Select packet or tone waveform')
    if type(request['backoff_qdb']) is not int or not 0 <= request['backoff_qdb'] <= 80:
        raise ValueError('Attenuation must be 0–80 quarter-dB steps')
    def bounded(name, high=30000):
        v = request[name]
        if type(v) is not int or not 1 <= v <= high:
            raise ValueError(name + ' is outside its finite range')
        return v
    def channel():
        v = request['channel']
        if type(v) is not int or v not in CHANNELS['24'] + CHANNELS['5']:
            raise ValueError('Select a supported 2.4 GHz or non-DFS 5 GHz channel')
        return v
    if mode == 'single':
        result = [(channel(), bounded('duration_ms'), 0)]
    elif mode == 'traverse':
        if request['band'] not in CHANNELS or request['speed'] not in ('fast', 'slow'):
            raise ValueError('Select a supported band and traversal speed')
        duration = 5000 if request['speed'] == 'fast' else 30000
        result = [(c, duration, 0) for c in CHANNELS[request['band']]]
    else:
        c, on, off, count = channel(), bounded('on_ms'), bounded('off_ms'), bounded('count', 30)
        result = [(c, on, off if n+1 < count else 0) for n in range(count)]
    if sum(on+off for _, on, off in result) > MAX_RUN_MS:
        raise ValueError('The complete run must finish within ten minutes')
    return result


def inventory():
    result = []
    for device in sdr.enumerate_boards():
        try:
            serial = board_id(device['serial'])
        except ValueError:
            continue
        row = {'serial': serial, 'compatible': False, 'generator_supported': False, 'busy': False}
        port = None
        guard = None
        try:
            def occupied():
                return next((r['owner'] for r in wc_resources.call({'op':'status'})
                             if 'maintenance' in r['resources'] or resource(serial) in r['resources']),None)
            owner=occupied()
            if owner:raise wc_resources.BusyError('Busy: '+owner)
            guard = locks([serial])
            guard.__enter__()
            # A firmware job may reserve maintenance while this snapshot waits
            # for the stable lock. Do not open its USB port after that handoff.
            owner=occupied()
            if owner:raise wc_resources.BusyError('Busy: '+owner)
            port = sdr.USB(device['port'])
            info = port.identity()
            if info.get('board', '').lower() != serial:
                raise ValueError('USB serial and firmware identity differ')
            row['info'] = info
            row['busy'] = info.get('mode') != 'sniffer' or bool(info.get('run')) or bool(info.get('ftm'))
            row['compatible'] = (info.get('shared_packet_pool') is True and info.get('fft_max') == 512
                                 and info.get('bands_mhz') == [[2400, 2483], [5150, 5895]])
            if info.get('firmware') == 'airhorn-dev' and info.get('generator_lease') == 2 and not row['busy']:
                line = port.command('TXINFO?')
                tx = json.loads(line.removeprefix('TXINFO ')) if line.startswith('TXINFO ') else {}
                row['rf_approval'] = wc_rf_approval.status(serial)
                row['generator_supported'] = (info.get('rf_approval') == 1 and tx.get('max_duration_ms') == 30000 and tx.get('lease_ms') == 5000
                    and isinstance(tx.get('channels'), list) and set(CHANNELS['24'] + CHANNELS['5']).issubset(tx['channels']) and tx.get('power_calibrated') is False)
        except (BlockingIOError, wc_resources.BusyError, sdr.ProtocolError) as error:
            row.update(busy=True, reason=str(error)[:160] or 'Board is in use')
        except (OSError, ValueError, TypeError, AttributeError, TimeoutError) as error:
            row['reason'] = str(error)[:160]
        finally:
            if port is not None:
                port.close()
            if guard is not None:
                guard.__exit__(None, None, None)
        result.append(row)
    return {'boards': result, 'present': bool(result), 'available': any(b['compatible'] and not b['busy'] for b in result),
            'bands': ['2', '5'], 'max_boards': 6, 'relative_uncalibrated': True, 'snapshot_gaps': True,
            'generator': {'channels': CHANNELS, 'max_burst_ms': 30000, 'max_run_ms': MAX_RUN_MS,
                          'operator_lease_seconds': OPERATOR_SECONDS, 'power_calibrated': False}}


@contextmanager
def locks(serials):
    """Stable identity locks survive CDC removal/reappearance during RF reboot."""
    directory = Path('/tmp') / f'wlc-c5-usb-{os.getuid()}'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Unsafe C5 lock directory')
    held = []
    try:
        for serial in sorted(set(map(board_id, serials))):
            fd = os.open(directory / serial.replace(':', ''), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(fd)
                raise wc_resources.BusyError('C5 board is already owned')
            held.append(fd)
        yield
    finally:
        for fd in held:
            os.close(fd)


@contextmanager
def reservation(serials, label):
    token = wc_resources.call({'op': 'acquire', 'resources': list(map(resource, serials)), 'owner': label}, path=os.environ.get('WC_C5_BROKER_SOCKET', wc_resources.SOCKET))['token']
    attached = False
    try:
        wc_resources.call({'op': 'attach', 'token': token}, path=os.environ.get('WC_C5_BROKER_SOCKET', wc_resources.SOCKET))
        attached = True
        with locks(serials):
            yield
    finally:
        wc_resources.call({'op': 'finish' if attached else 'release', 'token': token}, path=os.environ.get('WC_C5_BROKER_SOCKET', wc_resources.SOCKET))


class Board:
    def __init__(self, serial):
        self.serial = board_id(serial)
        self.port = None

    def close(self):
        if self.port is not None:
            self.port.close()
            self.port = None

    def connect(self):
        self.close()
        devices = [b for b in sdr.enumerate_boards() if b['serial'] == self.serial]
        if len(devices) != 1:
            raise OSError('The selected C5 is not connected')
        self.port = sdr.USB(devices[0]['port'])
        info = self.info()
        if info.get('board', '').lower() != self.serial:
            self.close()
            raise ValueError('USB serial and firmware identity differ')
        return info

    def query(self, command, prefix=None):
        self.port.write((command+'\n').encode('ascii'))
        deadline = time.monotonic()+3
        while True:
            reply = self.port.line(deadline=deadline)
            if reply.startswith('ERR '):
                raise ValueError(reply)
            if prefix is None or reply.startswith(prefix):
                return reply
            # Entry/exit boot can leave delayed MODE replies. Never repeat TX.
            if not reply.startswith(('MODE ', 'OK', 'BOOT ', 'ESP-ROM:', 'Build:', 'rst:', 'Saved PC:', 'SPIWP:', 'mode:', 'load:', 'entry ')):
                raise ValueError('Unexpected C5 reply')

    def info(self):
        value = json.loads(self.query('WLCINFO?', 'WLCINFO ')[8:])
        if not isinstance(value, dict):
            raise ValueError('Invalid C5 identity response')
        return value

    def reconnect(self, mode):
        self.close()
        deadline = time.monotonic()+10
        last = None
        while time.monotonic() < deadline:
            try:
                info = self.connect()
                if (mode is None or info.get('mode') == mode):
                    return info
            except (OSError, ValueError, TimeoutError) as error:
                last = error
            self.close()
            time.sleep(.1)
        raise TimeoutError('Selected C5 did not return'+(' in '+mode+' mode' if mode else '')) from last

    def idle(self):
        info = self.info()
        if info.get('board', '').lower() != self.serial or info.get('mode') != 'sniffer' or info.get('run') or info.get('ftm') or not info.get('ble_initialized'):
            raise ValueError('Idle BLE restoration is not confirmed')
        return info

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Coordinate exclusive, bounded USB snapshots from 1–6 WLAN Commander C5s.

Only compatible, already-flashed boards are used. This program never flashes.
JSONL on stdout is the SSH transport; diagnostics go to stderr.
"""
import argparse
import concurrent.futures
import dataclasses
import fcntl
import glob
import json
import math
import os
from pathlib import Path
import select
import signal
import stat
import struct
import sys
import termios
import threading
import time
import zlib

BANDS = {'24': (2400, 2483, 83), '5': (5150, 5895, 375)}
MAX_BOARDS = 6
STOP = threading.Event()


class ProtocolError(RuntimeError):
    pass


class CommandRejected(ProtocolError):
    def __init__(self, reply):
        self.reply = reply
        super().__init__(reply)


def process_start(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]


def session_file():
    directory = Path('/tmp') / f'wlc-esp-sdr-{os.getuid()}'
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProtocolError('Unsafe session directory ownership or permissions')
    return os.open(directory/'session', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)


class Session:
    def __init__(self, token=None):
        self.token = token

    def __enter__(self):
        self.fd = session_file()
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.fd)
            raise ProtocolError('An ESP-SDR group session is already running')
        self.release_confirmed = False
        self.record = {'pid': os.getpid(), 'start': process_start(os.getpid()),
                       'script': str(Path(__file__).resolve()), 'token': self.token}
        try:
            self.save()
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def save(self):
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.ftruncate(self.fd, 0)
        os.write(self.fd, json.dumps(self.record).encode())

    def __exit__(self, *_):
        self.record.update(finished_ms=time.time_ns()//1_000_000,
                           release_confirmed=self.release_confirmed)
        try:
            self.save()
        finally:
            os.close(self.fd)


def stop_session(token=None):
    fd = session_file()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raw = os.read(fd, 2048)
            if raw:
                record = json.loads(raw)
                if (token is None or record.get('token') == token) and not record.get('release_confirmed'):
                    raise ProtocolError('Previous session exited without confirming board restoration')
            return {'type': 'stopped', 'active': False}
        except BlockingIOError:
            pass
        record = json.loads(os.read(fd, 2048))
        if token is not None and record.get('token') != token:
            raise ProtocolError('Active group session belongs to another controller')
        pid = record['pid']
        script = str(Path(__file__).resolve())
        if (not isinstance(pid, int) or pid <= 1 or record['script'] != script or
                record['start'] != process_start(pid) or
                script.encode() not in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')):
            raise ProtocolError('Session process identity could not be verified')
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.lseek(fd, 0, os.SEEK_SET)
                finished = json.loads(os.read(fd, 2048))
                if not finished.get('release_confirmed'):
                    raise ProtocolError('Session exited without confirming board restoration')
                return {'type': 'stopped', 'active': True, 'release_confirmed': True}
            except BlockingIOError:
                time.sleep(.05)
        raise TimeoutError('ESP-SDR session did not finish releasing its boards')
    finally:
        os.close(fd)


@dataclasses.dataclass
class Snapshot:
    frequency: int
    bins: int
    frames: list
    start_ms: int
    end_ms: int


class USB:
    def __init__(self, path, timeout=3):
        self.path, self.timeout, self.pending = path, timeout, bytearray()
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CLOCAL | termios.CREAD | termios.CS8
            attrs[4] = attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = attrs[6][termios.VTIME] = 0
            # No modem-line ioctls: native USB RTS/DTR can reset the C5.
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        except BaseException:
            os.close(self.fd)
            raise

    def close(self):
        os.close(self.fd)

    def write(self, data):
        deadline = time.monotonic() + self.timeout
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.fd], [], remaining)[1]:
                raise TimeoutError(f'{self.path}: USB write timeout')
            try:
                count = os.write(self.fd, view)
            except BlockingIOError:
                continue
            view = view[count:]

    def read(self, size, deadline=None):
        deadline = deadline or time.monotonic() + self.timeout
        while len(self.pending) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                raise TimeoutError(f'{self.path}: USB read timeout')
            try:
                part = os.read(self.fd, 4096)
            except BlockingIOError:
                continue
            if not part:
                raise ConnectionError(f'{self.path}: USB disconnected')
            self.pending.extend(part)
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    def line(self, limit=4096, deadline=None):
        deadline = deadline or time.monotonic() + self.timeout
        result = bytearray()
        while len(result) < limit:
            byte = self.read(1, deadline)
            result.extend(byte)
            if byte == b'\n':
                return result.decode('ascii').strip()
        raise ProtocolError('USB response exceeded line limit')

    def command(self, text):
        self.write((text + '\n').encode('ascii'))
        return self.line()

    def expect(self, text, reply='OK'):
        actual = self.command(text)
        if actual != reply:
            if actual.startswith('ERR '):
                raise CommandRejected(actual)
            raise ProtocolError(f'{self.path}: {text}: {actual}')

    def identity(self):
        self.write(b'MODE?\n')
        deadline = time.monotonic() + self.timeout
        mode = None
        for _ in range(64):
            line = self.line(deadline=deadline)
            if line in ('MODE SNIFFER', 'MODE SPECTRUM', 'MODE GENERATOR'):
                mode = line
                break
            if any(error in line for error in ('assert failed', 'Guru Meditation', 'waiting for download')):
                raise ProtocolError(f'{self.path}: boot failure: {line}')
        if mode is None:
            raise ProtocolError(f'{self.path}: no combined firmware mode reply')
        raw = self.command('WLCINFO?')
        if not raw.startswith('WLCINFO '):
            raise ProtocolError(f'{self.path}: no combined firmware identity')
        info = json.loads(raw[8:])
        if (info.get('firmware') not in ('sdr-dev', 'airhorn-dev') or info.get('fft_max') != 512 or
                info.get('bands_mhz') != [[2400, 2483], [5150, 5895]]):
            raise ProtocolError(f'{self.path}: unsupported firmware capabilities')
        return info


def decode_frame(frame, bins, sequence, previous_index):
    if len(frame) != bins + 32 or frame[:4] != b'SPC1':
        raise ProtocolError('Invalid spectrum frame size or magic')
    if zlib.crc32(frame[:-4]) != struct.unpack_from('<I', frame, len(frame)-4)[0]:
        raise ProtocolError('Spectrum CRC mismatch')
    seq, index, pairs, units, flags, gain, reserved, log_bins, encoding = struct.unpack_from('<IQIHBBHBB', frame, 4)
    if (seq != sequence or (previous_index is not None and index <= previous_index) or
            pairs != bins or units != 1 or reserved != 0 or 1 << log_bins != bins or
            encoding != 2 or flags != 9):
        raise ProtocolError('Invalid spectrum sequence, geometry, encoding or snapshot flags')
    return {'index': index, 'gain_index': gain, 'levels': frame[28:-4]}


def capture(port, frequency, bins, dwell_ms):
    port.expect(f'FREQ {frequency}')
    started = time.time_ns() // 1_000_000
    header = port.command(f'SPEC {dwell_ms} 1 1 1 0 {bins}')
    if header != f'SPEC {bins} 80000000 {bins} {frequency}':
        raise ProtocolError(f'Unexpected spectrum header: {header}')
    frames, previous = [], None
    deadline = time.monotonic() + 3 + dwell_ms / 1000
    while len(frames) < 2048:
        magic = port.read(4, deadline)
        if magic == b'SPEC':
            end = ('SPEC' + port.line(deadline=deadline)).split()
            if (len(end) != 13 or end[0] != 'SPECEND' or end[1] != '0' or not frames or
                    int(end[8]) != len(frames) or end[-1] != '0'):
                raise ProtocolError(f'Incomplete spectrum snapshot: {end}')
            return Snapshot(frequency, bins, frames, started, time.time_ns() // 1_000_000)
        frame = decode_frame(magic + port.read(bins+28, deadline), bins, len(frames), previous)
        frames.append(frame)
        previous = frame['index']
    raise ProtocolError('Spectrum frame count exceeds bound')


def tile_centers(band):
    low, high, _ = BANDS[band]
    centers = list(range(low+10, high-9, 20))
    if centers[-1] + 10 < high:
        centers.append(high-10)
    return centers


def assignments(centers, boards):
    if not 1 <= boards <= MAX_BOARDS:
        raise ValueError('One to six boards are supported')
    return [centers[index::boards] for index in range(boards)]


def assemble(band, pieces, board_count, sweep_ms):
    low, high, count = BANDS[band]
    step = (high-low) / count
    values = [None] * count
    tiles = []
    for serial, snapshots in pieces:
        for snapshot in snapshots:
            # Payload FFT order is unshifted: bin 0 is DC, upper half negative.
            # Retain the central 20 MHz of each 80 MS/s snapshot, with 40 MHz RF filter.
            for frame in snapshot.frames:
                for index, value in enumerate(frame['levels']):
                    signed = index if index < snapshot.bins//2 else index-snapshot.bins
                    frequency = snapshot.frequency + signed * 80 / snapshot.bins
                    if not snapshot.frequency-10 <= frequency < snapshot.frequency+10:
                        continue
                    target = math.floor((frequency-low)/step)
                    if 0 <= target < count:
                        old = values[target]
                        values[target] = value if old is None else max(old, value)
            tiles.append({'board': serial, 'center_mhz': snapshot.frequency,
                          'start_ms': snapshot.start_ms, 'end_ms': snapshot.end_ms,
                          'snapshot_frames': len(snapshot.frames),
                          'sample_indices': [frame['index'] for frame in snapshot.frames],
                          'gain_indices': sorted({frame['gain_index'] for frame in snapshot.frames})})
    complete = all(value is not None for value in values)
    present = [value for value in values if value is not None]
    return {'type': 'frame' if complete else 'partial', 'source': 'esp_sdr',
            'band': 0 if band == '24' else 1, 'band_label': '2.4 GHz' if band == '24' else '5 GHz',
            'samples': values, 'bins': count, 'start_mhz': low+step/2, 'step_mhz': step,
            'min_relative': min(present) if present else None,
            'max_relative': max(present) if present else None,
            'units': 'relative_encoded_fft', 'calibrated': False, 'snapshot_gaps': True,
            'complete': complete, 'missing_bins': [i for i,v in enumerate(values) if v is None],
            'board_count': board_count, 'sweep_ms': sweep_ms,
            'timestamp_ms': time.time_ns()//1_000_000, 'tiles': tiles,
            'label': f'ESP-SDR · {board_count} board(s) · relative · gapped snapshots'}


def enumerate_boards():
    boards = []
    for name in sorted(glob.glob('/sys/class/tty/ttyACM*')):
        node = Path(name).resolve()
        for parent in (node, *node.parents):
            try:
                vid = (parent/'idVendor').read_text().strip().lower()
                pid = (parent/'idProduct').read_text().strip().lower()
                serial = (parent/'serial').read_text().strip().lower()
            except OSError:
                continue
            if vid == '303a' and pid == '1001':
                boards.append({'port': '/dev/'+Path(name).name, 'serial': serial})
            break
    return sorted(boards, key=lambda board: board['serial'])


def probe(board):
    port = None
    try:
        port = USB(board['port'])
        info = port.identity()
        if info.get('board', '').lower() != board['serial']:
            raise ProtocolError('USB serial and firmware board identity differ')
        return {**board, 'compatible': True, 'info': info}
    except Exception as error:
        return {**board, 'compatible': False, 'error': str(error)}
    finally:
        if port is not None:
            port.close()


def emit(value):
    print(json.dumps(value, separators=(',', ':'), allow_nan=False), flush=True)


def scan_board(port, serial, centers, bins, dwell_ms):
    snapshots = []
    for center in centers:
        if STOP.is_set():
            break
        snapshots.append(capture(port, center, bins, dwell_ms))
    return serial, snapshots


def stream(args, boards, session=None):
    selected = [board for board in boards if not args.board or board['serial'] in args.board]
    if args.board and len(selected) != len(set(args.board)):
        raise ProtocolError('One or more selected board identities are absent')
    if not args.board:
        selected = selected[:MAX_BOARDS]
    if not 1 <= len(selected) <= MAX_BOARDS:
        raise ProtocolError('Connect one to six boards with the combined firmware')
    centers = tile_centers(args.band)
    unused = selected[len(centers):]
    selected = selected[:len(centers)]
    ports = []
    entered = []
    uncertain = []
    try:
        # Validate all identities before changing any radio mode. Failed acquisition
        # releases only boards whose MODE SPECTRUM was accepted by this process.
        for board in selected:
            port = USB(board['port']); ports.append(port)
            info = port.identity()
            if info.get('board', '').lower() != board['serial']:
                raise ProtocolError('USB serial and firmware identity differ')
            if info.get('mode') != 'sniffer' or info.get('run') or info.get('ftm'):
                raise ProtocolError(f"{board['serial']}: board is busy")
        for board, port in zip(selected, ports):
            if STOP.is_set():
                return
            try:
                port.expect('MODE SPECTRUM')
            except CommandRejected as error:
                if error.reply != 'ERR busy':
                    uncertain.append(port)
                raise
            except Exception:
                # Losing the acknowledgment does not prove the transition failed.
                uncertain.append(port)
                raise
            entered.append(port)
            port.expect('BANDWIDTH 40')
            port.expect(f'GAIN MANUAL {args.gain}')
            port.expect('DC 1')
        plan = assignments(centers, len(selected))
        emit({'type': 'started', 'source': 'esp_sdr', 'boards': selected,
              'unused_boards': unused,
              'assignments_mhz': plan, 'band': args.band, 'fixed_gain_index': args.gain,
              'units': 'relative_encoded_fft', 'snapshot_gaps': True})
        deadline = time.monotonic() + args.duration
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(selected)) as pool:
            while not STOP.is_set() and time.monotonic() < deadline:
                started = time.monotonic()
                futures = [pool.submit(scan_board, port, board['serial'], centers, args.bins, args.dwell_ms)
                           for board, port, centers in zip(selected, ports, plan)]
                pieces = [future.result() for future in futures]
                if STOP.is_set():
                    break
                frame = assemble(args.band, pieces, len(selected), (time.monotonic()-started)*1000)
                emit(frame)
                if not frame['complete']:
                    raise ProtocolError('Incomplete selected-band coverage')
                STOP.wait(max(0, .1-(time.monotonic()-started)))
    finally:
        STOP.set()
        release_errors = []
        for port in entered + uncertain:
            try:
                port.expect('RELEASE')
                info = port.identity()
                if info.get('mode') != 'sniffer' or info.get('run') or info.get('ftm') or not info.get('ble_initialized'):
                    raise ProtocolError('Idle BLE restoration not confirmed')
            except Exception as error:
                release_errors.append({'port': port.path, 'error': str(error)})
        for port in ports:
            port.close()
        if session is not None:
            session.release_confirmed = not release_errors
        if release_errors:
            print(json.dumps({'type': 'release_error', 'boards': release_errors}), file=sys.stderr)
        else:
            print(json.dumps({'type': 'released', 'boards': len(entered)}), file=sys.stderr)
        if release_errors:
            raise ProtocolError('One or more board releases could not be confirmed; lease recovery remains unverified')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    stopping = commands.add_parser('stop')
    stopping.add_argument('--session-id')
    listing = commands.add_parser('list'); listing.add_argument('--probe', action='store_true')
    streaming = commands.add_parser('stream')
    streaming.add_argument('--band', choices=BANDS, required=True)
    streaming.add_argument('--board', action='append', default=[], type=str.lower)
    streaming.add_argument('--duration', type=float, default=600)
    streaming.add_argument('--dwell-ms', type=int, default=50)
    streaming.add_argument('--bins', type=int, choices=[256, 512], default=512)
    streaming.add_argument('--gain', type=int, default=40)
    streaming.add_argument('--session-id')
    args = parser.parse_args()
    if args.command == 'stream' and (not 0 < args.duration <= 600 or not 1 <= args.dwell_ms <= 1000 or not 0 <= args.gain < 90):
        parser.error('Duration must be 0–600 s, dwell 1–1000 ms, gain index 0–89')
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, lambda *_: STOP.set())
    try:
        if args.command == 'stop':
            emit(stop_session(args.session_id))
        elif args.command == 'list':
            boards = enumerate_boards()
            emit({'source': 'esp_sdr', 'boards': [probe(board) for board in boards] if args.probe else boards})
        else:
            with Session(args.session_id) as session:
                stream(args, enumerate_boards(), session)
    except BrokenPipeError:
        return 0
    except Exception as error:
        print(json.dumps({'type': 'error', 'error': str(error)}), file=sys.stderr)
        try:
            emit({'type': 'error', 'error': str(error)})
        except BrokenPipeError:
            pass
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

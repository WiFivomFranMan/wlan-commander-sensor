#!/usr/bin/python3
"""Bounded USB spectrum reader.

USB devices never retune a WLAN interface. One leased process owns a device;
observers consume its latest frame, rather than opening another USB reader.
"""
import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import statistics
import subprocess
import sys
import termios
import time

sys.path.insert(0, '/usr/local/lib/wc-unified')
import wc_resources

IDS = {'wipry': ('26ae', '000c'), 'nxt2000': ('2c2b', '5740')}
PLANS = {'2': (2400., 100., 256), '5': (5150., 710., 512), '6': (5925., 1200., 768)}


def devices(source, root=Path('/sys/bus/usb/devices')):
    found = []
    for device in root.iterdir():
        try:
            if tuple((device / name).read_text().strip().lower() for name in ('idVendor', 'idProduct')) == IDS[source]:
                found.append(device)
        except OSError:
            pass
    return found


@contextmanager
def reservation(source):
    matches = devices(source)
    if len(matches) != 1:
        raise ValueError('Connect exactly one ' + source + ' analyzer')
    device = matches[0]
    paths = {f'/dev/bus/usb/{int((device / "busnum").read_text()):03d}/{int((device / "devnum").read_text()):03d}'}
    paths.update('/dev/' + p.name for p in device.glob('**/ttyACM*') if p.name.startswith('ttyACM'))
    # Recognize a legacy SSH/app reader before acquiring a managed lease.
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if int(process.name) != os.getpid() and any(os.readlink(fd) in paths for fd in (process / 'fd').iterdir()):
                raise wc_resources.BusyError('Analyzer already open by PID ' + process.name)
        except (FileNotFoundError, ProcessLookupError):
            continue
    with open('/run/wc-' + source + '-spectrum.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = wc_resources.call(dict(op='acquire', resources=['usb-' + source], owner=source + ' spectrum'))['token']
        attached = False
        try:
            wc_resources.call(dict(op='attach', token=token))
            attached = True
            yield device
        finally:
            wc_resources.call(dict(op='finish' if attached else 'release', token=token))


class NxtParser:
    """Binary payloads can contain delimiters/newlines. Only size frames them."""
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        if len(self.buffer) > 131072:
            raise ValueError('NXT receive buffer overflow')
        result = []
        while True:
            pos = self.buffer.find(b'resp(')
            if pos < 0:
                self.buffer[:] = self.buffer[-4:]
                return result
            del self.buffer[:pos]
            marker, end = self.buffer.find(b'fft=['), self.buffer.find(b')')
            if end >= 0 and (marker < 0 or end < marker):
                text = bytes(self.buffer[:end + 1])
                del self.buffer[:end + 1]
                if b'scan=' in text and b'scan=SUCCESS' not in text:
                    raise ValueError('NXT rejected scan command')
                continue
            if marker < 0:
                if len(self.buffer) > 4096:
                    raise ValueError('NXT header overflow')
                return result
            if marker > 4096:
                raise ValueError('NXT header overflow')
            header = bytes(self.buffer[:marker]).decode('ascii')
            fields = dict(re.findall(r'(\w+)=([^,]+)', header))
            size = int(fields.get('size', '0'))
            if not 1 <= size <= 32768 or fields.get('scan') != 'SUCCESS':
                raise ValueError('Invalid NXT frame header')
            payload = marker + 5
            finish = payload + size + 9
            if len(self.buffer) < finish:
                return result
            if self.buffer[payload + size:finish] != b']fft_end)':
                raise ValueError('NXT payload terminator mismatch')
            start, stop = map(float, fields['freq'].split('-'))
            if not (math.isfinite(start) and math.isfinite(stop) and 2000 <= start < stop <= 8000):
                raise ValueError('Invalid NXT frequency range')
            samples = [-95 + min(v, 150) * .5 for v in self.buffer[payload:payload + size]]
            result.append(dict(start_mhz=start, end_mhz=stop, samples=samples,
                               saturation=int(fields.get('saturation', '0'))))
            del self.buffer[:finish]


class Sweeps:
    """Emit on frequency wrap. Preserve measured coordinates and explicit gaps."""
    def __init__(self):
        self.pending = []
        self.shapes = []

    def push(self, frame):
        completed = self.flush() if self.pending and frame['start_mhz'] <= self.pending[-1]['start_mhz'] else None
        self.pending.append(frame)
        if len(self.pending) > 128 or sum(len(f['samples']) for f in self.pending) > 65536:
            raise ValueError('NXT sweep overflow')
        return completed

    def flush(self):
        if not self.pending:
            return None
        frames, self.pending = self.pending, []
        start = min(f['start_mhz'] for f in frames)
        stop = max(f['end_mhz'] for f in frames)
        if self.shapes:
            start = min(start, statistics.median(s[0] for s in self.shapes))
            stop = max(stop, statistics.median(s[1] for s in self.shapes))
        steps = [(f['end_mhz'] - f['start_mhz']) / (len(f['samples']) - 1) for f in frames if len(f['samples']) > 1]
        if not steps:
            raise ValueError('NXT sweep has no frequency spacing')
        step = statistics.median(steps)
        count = math.ceil((stop - start) / step) + 1
        if not 1 <= count <= 65536:
            raise ValueError('NXT sweep grid overflow')
        bins = [None] * count
        for f in frames:
            spacing = (f['end_mhz'] - f['start_mhz']) / max(1, len(f['samples']) - 1)
            for i, value in enumerate(f['samples']):
                position = round((f['start_mhz'] + i * spacing - start) / step)
                if 0 <= position < count:
                    bins[position] = value
        self.shapes.append((min(f['start_mhz'] for f in frames), max(f['end_mhz'] for f in frames)))
        self.shapes = self.shapes[-9:]
        return dict(samples=bins, start_mhz=start, step_mhz=step, units='dBm',
                    device_scaled=True, uncalibrated=True, source='nxt2000',
                    saturation=any(f['saturation'] for f in frames), missing_bins=bins.count(None))


def bounded_frame(frame, limit=1024):
    bins = frame['samples']
    if len(bins) > limit:
        stride = math.ceil(len(bins) / limit)
        # Full equal-width buckets only. A bucket containing any missing
        # measurement stays blank; never bridge an unmeasured interval.
        groups = [bins[i:i + stride] for i in range(0, len(bins) - stride + 1, stride)]
        frame = {**frame, 'native_bins': len(bins), 'aggregation': 'peak',
                 'samples': [None if None in group else max(group) for group in groups],
                 'start_mhz': frame['start_mhz'] + (stride - 1) / 2 * frame['step_mhz'],
                 'step_mhz': frame['step_mhz'] * stride,
                 'omitted_tail_bins': len(bins) % stride}
    return frame


def emit(frame):
    print(json.dumps(bounded_frame(frame), allow_nan=False), flush=True)


def nxt(device, band, seconds):
    ports = sorted({p.name for p in device.glob('**/ttyACM*') if p.name.startswith('ttyACM')})
    if len(ports) != 1:
        raise ValueError('NXT serial port is ambiguous or absent')
    fd = os.open('/dev/' + ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, termios.TIOCEXCL)
        attributes = termios.tcgetattr(fd)
        attributes[0] = attributes[1] = attributes[3] = 0
        attributes[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attributes[4] = attributes[5] = termios.B230400
        attributes[6][termios.VMIN], attributes[6][termios.VTIME] = 0, 0
        termios.tcsetattr(fd, termios.TCSANOW, attributes)
        termios.tcflush(fd, termios.TCIOFLUSH)
        parser, sweeps = NxtParser(), Sweeps()
        os.write(fd, f'scan(id=0, band={band}, antenna=internal)\r\n'.encode())
        deadline, received, emitted = time.monotonic() + seconds, time.monotonic(), 0.
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], .1)[0]:
                if time.monotonic() - received > 30:
                    raise ValueError('NXT did not deliver data for 30 seconds')
                continue
            chunk = os.read(fd, 32768)
            if not chunk:
                raise ValueError('NXT disconnected')
            received = time.monotonic()
            for segment in parser.feed(chunk):
                frame = sweeps.push(segment)
                if frame and time.monotonic() - emitted >= .1:
                    emit(frame)
                    emitted = time.monotonic()
    finally:
        try:
            os.write(fd, b'stopScan(id=0)\r\n')
        finally:
            os.close(fd)


def wipry(band, seconds):
    command = ['/usr/local/bin/wipry-streamer', '--jsonl', '--live', '--band', str(('2', '5', '6').index(band))]
    def bind_child():
        parent = os.getppid()
        if ctypes.CDLL(None).prctl(1, signal.SIGTERM) != 0 or parent != os.getppid():
            os._exit(1)
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=None, bufsize=0, preexec_fn=bind_child)
    try:
        deadline, last, received = time.monotonic() + seconds, 0., time.monotonic()
        buffer = bytearray()
        while time.monotonic() < deadline:
            if not select.select([child.stdout], [], [], .1)[0]:
                if time.monotonic() - received > 15:
                    raise ValueError('WiPry did not deliver data for 15 seconds')
                continue
            chunk = os.read(child.stdout.fileno(), 32768)
            if not chunk:
                raise ValueError('WiPry stopped')
            buffer.extend(chunk)
            if len(buffer) > 131072:
                raise ValueError('WiPry frame buffer overflow')
            while b'\n' in buffer:
                line, _, rest = buffer.partition(b'\n')
                buffer[:] = rest
                if len(line) > 65536:
                    raise ValueError('WiPry frame overflow')
                value = json.loads(line)
                if value.get('type') == 'error':
                    raise ValueError(str(value)[:512])
                if value.get('type') != 'frame':
                    continue
                received = time.monotonic()
                if time.monotonic() - last < .1:
                    continue
                bins = value.get('samples')
                start, span, native = PLANS[band]
                if not isinstance(bins, list) or len(bins) != native or any(type(v) not in (int, float) or not math.isfinite(v) for v in bins):
                    raise ValueError('Invalid native WiPry frame')
                emit(dict(source='wipry', units='dBm', device_scaled=True, uncalibrated=True,
                          samples=bins, start_mhz=start, step_mhz=span / native))
                last = time.monotonic()
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', choices=IDS, required=True)
    parser.add_argument('--band', choices=PLANS, required=True)
    parser.add_argument('--seconds', type=int, default=600)
    args = parser.parse_args()
    if os.geteuid() != 0 or not 1 <= args.seconds <= 600:
        raise ValueError('Root and a bounded 1–600 second session are required')
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, signal.SIGTERM) != 0 or parent != os.getppid():
        raise ValueError('Cannot bind helper to parent lifetime')
    for event in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(event, lambda *_: sys.exit(0))
    with reservation(args.source) as device:
        if args.source == 'nxt2000':
            nxt(device, args.band, args.seconds)
        else:
            wipry(args.band, args.seconds)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)

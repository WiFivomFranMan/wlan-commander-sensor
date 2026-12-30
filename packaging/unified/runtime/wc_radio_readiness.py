"""State each radio's identity, regulatory unlock and tunable channels, once per change.

Writes /run/wlan-commander/radio-inventory.json (schema `wlan-commander.radio-inventory`,
version 1). The file states facts and
never advice: the phone decides whether they still describe the sensor in front of it.

Runs at boot, after a wireless phy is added or removed (udev), after the regulatory country
setting changes (wc-radio-readiness.path), after a WCN7850 reloads its firmware (udev), and at
most three times more when a radio was busy.
It is not a daemon and never polls. It writes only to /run.

Per radio, in order:
1. Identity: sysfs bus path, vendor/device/subsystem ids, driver and MAC. Never the phy number
   or an interface name: those renumber.
2. Regulatory unlock, Intel (self-managed) only, when the phy has not learned a country yet.
   Every monitor on the phy is DOWN while a managed interface on the SAME phy scans: on the
   in-tree iwlmld driver a monitor that is UP beside an UP managed interface asserts the
   firmware (measured on a BE200). A general scan is triggered first, a targeted
   6 GHz scan follows for UNII-6..8, and the learned country is read before anything is
   lowered. Never `iw reg set`.
3. Tuning: one representative channel per unlocked segment and every width, on the monitor,
   with a short receive check. Bounded per radio.
4. Receiver prime, Qualcomm WCN7850 (ath12k) only, once per firmware load: one managed-mode scan
   of a 5 GHz channel with every monitor on the phy DOWN. After a power-on, the first use of
   6 GHz followed by the monitor going down and up leaves that card about 30 dB deaf from 2422 MHz
   up. The tuning is such a use. Only a scan AFTER it brings the receiver back, and then for good.
5. Everything is left as it was found: same interfaces, admin states and monitor channels.

A radio that a capture, scan or client/AP interface is using is never touched: it is recorded
as deferred, and a retry timer looks again later.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wc_capabilities  # noqa: E402
import wc_management  # noqa: E402
import wc_resources  # noqa: E402
import wc_settings  # noqa: E402

SCHEMA = 'wlan-commander.radio-inventory'
SCHEMA_VERSION = 1
OUTPUT = Path('/run/wlan-commander/radio-inventory.json')
RETRIES = Path('/run/wlan-commander/radio-readiness.retries')
ASSERTED = Path('/run/wlan-commander/radio-readiness.asserted')
PRIMED = Path('/run/wlan-commander/radio-readiness.primed')
MONITOR_LOCK = Path('/run/wc-monitor.lock')
DEFAULTS = Path('/etc/default/wc-radio-readiness')
OWNER = 'Radio readiness check (a few seconds)'
MAX_RETRIES = 3
MAX_PASSES = 3

SEGMENTS = (  # segment, lowest and highest 20 MHz channel centre, MHz
    ('2.4', 2412, 2484),
    ('5-unii1', 5180, 5240),
    ('5-unii2', 5260, 5320),
    ('5-unii2e', 5500, 5720),
    ('5-unii3', 5745, 5825),
    ('5-unii4', 5845, 5885),
    ('6-unii5', 5935, 6415),
    ('6-unii6', 6435, 6515),
    ('6-unii7', 6535, 6855),
    ('6-unii8', 6875, 7115),
)
WIDTHS = {'2.4': (20, 40), '5': (20, 40, 80, 160), '6': (20, 40, 80, 160, 320)}
# 5 GHz blocks by first channel. A width a block list does not name is never tried there.
FIVE_GHZ_BLOCKS = {
    40: (36, 44, 52, 60, 100, 108, 116, 124, 132, 140, 149, 157, 165, 173),
    80: (36, 52, 100, 116, 132, 149, 165),
    160: (36, 100, 149),
}
SIX_GHZ_ANCHORS = ('5975', '6115', '6535', '6895')  # UNII-5..8; the anchors core also scans
CHIPS = {
    ('8086', '272b'): 'Intel BE200', ('8086', '2725'): 'Intel AX210', ('8086', '2723'): 'Intel AX200',
    ('8086', '51f0'): 'Intel AX211', ('8086', '51f1'): 'Intel AX211', ('8086', '54f0'): 'Intel AX211',
    ('8086', '7af0'): 'Intel AX211', ('8086', '7e40'): 'Intel BE201', ('8086', 'a840'): 'Intel BE201',
    ('0e8d', '7961'): 'MT7921U', ('0e8d', '7925'): 'MT7925U', ('0846', '9072'): 'MT7925U',  # Netgear A9000
    ('14c3', '7961'): 'MT7921',
    ('14c3', '7925'): 'MT7925', ('14c3', '0717'): 'MT7925', ('17cb', '1107'): 'Qualcomm WCN7850',
    ('17cb', '1103'): 'Qualcomm WCN6855', ('02d0', 'a9a6'): 'Broadcom BCM43455',
    ('02d0', '4345'): 'Broadcom BCM43455', ('02d0', 'a9bf'): 'Broadcom BCM43456',
    ('10ec', '8852'): 'Realtek RTL8852AE', ('10ec', 'b852'): 'Realtek RTL8852BE',
    ('10ec', '8922'): 'Realtek RTL8922AE',
}
# Interfaces are never created on these: brcmfmac leaks virtual interfaces, and its monitor
# needs nexmon activation that only a capture performs.
NO_TEMPORARY_INTERFACES = {'brcmfmac'}
# WCN7850: 6 GHz use, then the monitor down and up, leaves the 2.4 GHz receiver about 30 dB low; the
# tuning above does exactly that. Only a managed-mode 5 or 6 GHz scan afterwards restores the gain:
# 0.3 s of it was too short, 1.0 s worked every time. It then outlived more 6 GHz use, firmware
# restarts and driver reloads, but a scan before the first 6 GHz use protected from nothing.
PRIME_DEVICES = {('17cb', '1107')}
PRIME_FREQ = 5180
PRIME_SECONDS = 1.0
ASSERT_MARKERS = ('Microcode SW error', 'ADVANCED_SYSASSERT', 'Hardware restart was requested',
                  'Device error - SW reset')
DFS = {'DFS-FCC': 'FCC', 'DFS-ETSI': 'ETSI', 'DFS-JP': 'JP'}


class Busy(Exception):
    """The radio is in use: a capture, a scan, a reservation or an UP client/AP interface."""


class Vanished(Exception):
    """The phy disappeared while it was being examined."""


# ---------------------------------------------------------------------------- environment

class System:
    """Everything that touches the machine, replaceable in tests."""

    def __init__(self, sysfs=Path('/sys'), run=subprocess.run, clock=time.monotonic, sleep=time.sleep,
                 broker=wc_resources.call, packet_owners=wc_resources.legacy_packet_owners,
                 output=OUTPUT, retries=RETRIES, asserted=ASSERTED, primed=PRIMED, monitor_lock=MONITOR_LOCK,
                 settings=wc_settings.SETTINGS, defaults=DEFAULTS, kmsg='/dev/kmsg',
                 proc=Path('/proc'), listener=None, drvinfo=None, now=None,
                 management_marker=wc_management.MARKER, live_root=Path('/run')):
        self.sysfs, self.run, self.clock, self.sleep = Path(sysfs), run, clock, sleep
        self.broker, self.packet_owners = broker, packet_owners
        self.output, self.retries, self.asserted = Path(output), Path(retries), Path(asserted)
        self.primed = Path(primed)
        self.monitor_lock, self.settings, self.defaults = Path(monitor_lock), Path(settings), Path(defaults)
        self.kmsg, self.proc = kmsg, Path(proc)
        self.management_marker = Path(management_marker)
        self.live_root = Path(live_root)
        self.listener = listener or PacketListener
        self.drvinfo = drvinfo or ethtool_drvinfo
        self.now = now or (lambda: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))

    def sh(self, args, timeout=10):
        try:
            result = self.run(args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, '', 'timed out after %ss' % timeout
        except OSError as error:
            return 127, '', str(error)
        return result.returncode, result.stdout or '', result.stderr or ''

    def boot_id(self):
        try:
            return (self.proc / 'sys/kernel/random/boot_id').read_text().strip()
        except OSError:
            return ''

    def uptime(self):
        try:
            return float((self.proc / 'uptime').read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0

    def phys(self):
        try:
            return sorted((p.name for p in (self.sysfs / 'class/ieee80211').iterdir()
                           if re.fullmatch(r'phy[0-9]+', p.name)), key=lambda n: int(n[3:]))
        except OSError:
            return []


def read(path, default=''):
    try:
        return Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return default


def hexid(value):
    value = value.strip().lower()
    return value[2:] if value.startswith('0x') else value


def config(path):
    values = dict(RADIO_READINESS_UNLOCK='on', RADIO_READINESS_TUNE='on', RADIO_READINESS_PRIME='on',
                  RADIO_READINESS_BOOT_SETTLE='30', RADIO_READINESS_TUNE_BUDGET='20')
    for line in read(path).splitlines():
        match = re.fullmatch(r'\s*([A-Z_]+)\s*=\s*"?([^"#]*?)"?\s*(?:#.*)?', line)
        if match and match[1] in values:
            values[match[1]] = match[2].strip()
    return values


# ---------------------------------------------------------------------------- identity

def fingerprint(sysfs, phy):
    """The same five reads the phone's one-line probe makes, so the two cannot disagree."""
    base = Path(sysfs) / 'class/ieee80211' / phy
    device = base / 'device'
    if not base.exists():
        raise Vanished(phy)
    real = os.path.realpath(device)
    devices = os.path.realpath(Path(sysfs) / 'devices') + '/'
    bus_path = real[len(devices):] if real.startswith(devices) else real.lstrip('/')
    driver = os.path.basename(os.path.realpath(device / 'driver')) if (device / 'driver').exists() else ''
    vendor = read(device / 'vendor') or read(device / '..' / 'idVendor')
    product = read(device / 'device') or read(device / '..' / 'idProduct')
    return dict(bus_path=bus_path, vendor_id=hexid(vendor), device_id=hexid(product),
                subsystem_device_id=hexid(read(device / 'subsystem_device')), driver=driver,
                mac=read(base / 'macaddress').lower())


def key(print_):
    return '%s|%s:%s:%s|%s|%s' % (print_['bus_path'], print_['vendor_id'], print_['device_id'],
                                  print_['subsystem_device_id'], print_['driver'], print_['mac'])


def chip(print_):
    known = CHIPS.get((print_['vendor_id'], print_['device_id']))
    if known:
        return known
    ids = ':'.join(v for v in (print_['vendor_id'], print_['device_id']) if v)
    return ' '.join(v for v in (print_['driver'] or 'unknown', ids) if v)


def ethtool_drvinfo(interface):
    """(driver version, firmware version) from SIOCETHTOOL/ETHTOOL_GDRVINFO, no fork."""
    import ctypes
    data = ctypes.create_string_buffer(struct.pack('I', 3) + bytes(192))
    request = bytearray(struct.pack('16sP', interface.encode()[:15], ctypes.addressof(data)).ljust(40, b'\0'))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        fcntl.ioctl(probe.fileno(), 0x8946, request)
    raw = data.raw
    text = lambda start: raw[start:start + 32].split(b'\0', 1)[0].decode(errors='replace').strip()  # noqa: E731
    return text(36), text(68)


def versions(system, driver, interfaces):
    for interface in interfaces:
        try:
            return system.drvinfo(interface)
        except OSError:
            continue
    return read(system.sysfs / 'module' / driver / 'version') if driver else '', ''


# ---------------------------------------------------------------------------- iw parsing

def parse_iw_dev(text):
    """{interface: {phy, type, channel}} where channel is {freq, width, center1, noht} or None."""
    interfaces, phy, current = {}, None, None
    for line in text.splitlines():
        stripped = line.strip()
        match = re.fullmatch(r'phy#(\d+)', stripped)
        if match:
            phy, current = 'phy' + match[1], None
            continue
        match = re.fullmatch(r'Interface (\S+)', stripped)
        if match:
            current = interfaces[match[1]] = dict(phy=phy, type=None, channel=None)
            continue
        if current is None:
            continue
        if stripped.startswith('type '):
            current['type'] = stripped[5:].strip()
        match = re.match(r'channel \d+ \((\d+)(?:\.\d+)? MHz\), width: (\d+) MHz( \(no HT\))?'
                         r'(?:, center1: (\d+)(?:\.\d+)? MHz)?', stripped)
        if match:
            current['channel'] = dict(freq=int(match[1]), width=int(match[2]), noht=bool(match[3]),
                                      center1=int(match[4]) if match[4] else int(match[1]))
    return interfaces


def parse_reg(text):
    """(global (country, dfs), {phy: (country, dfs)} for self-managed phys)."""
    scope, glob, phys = None, ('00', 'unset'), {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == 'global':
            scope = 'global'
            continue
        match = re.fullmatch(r'phy#(\d+)(?: \(self-managed\))?', stripped)
        if match:
            scope = 'phy' + match[1] if 'self-managed' in stripped else None
            continue
        match = re.match(r'country ([A-Z0-9]{2}): (\S+)', stripped)
        if match and scope:
            value = (match[1], DFS.get(match[2], 'unset'))
            if scope == 'global':
                glob = value
            else:
                phys[scope] = value
            scope = None
    return glob, phys


def segment_states(frequencies, known=True):
    states = {}
    for name, low, high in SEGMENTS:
        if not known:
            states[name] = 'unknown'
            continue
        inside = [f for f in frequencies if low <= f['mhz'] <= high]
        states[name] = ('not-supported' if not inside else
                        'unlocked' if any(not f['disabled'] for f in inside) else 'locked')
    return states


def band_of(segment):
    return segment.split('-', 1)[0]


def width_args(freq, width):
    """`iw set freq` arguments in the forms core uses, or None where no such channel exists."""
    if freq < 3000:
        channel = (freq - 2407) // 5
        if width == 20:
            return [str(freq), 'NOHT']
        if width == 40 and 1 <= channel <= 13:
            return [str(freq), 'HT40+' if channel <= 7 else 'HT40-']
        return None
    if freq < 5925:
        channel = (freq - 5000) // 5
        if width == 20:
            return [str(freq), 'NOHT']
        span = width // 20 * 4
        for start in FIVE_GHZ_BLOCKS.get(width, ()):
            if start <= channel < start + span:
                if width == 40:
                    return [str(freq), 'HT40+' if channel == start else 'HT40-']
                return [str(freq), str(width), str(5000 + 5 * (start + span // 2 - 2))]
        return None
    channel = (freq - 5950) // 5
    if freq == 5935 or (freq - 5955) % 20:
        return [str(freq), 'NOHT'] if width == 20 else None
    if width == 20:
        return [str(freq), 'NOHT']
    index, blocks = (channel - 1) // 4, width // 20
    block = index // blocks
    if (block + 1) * blocks - 1 > 58 or (width == 320 and block * blocks + blocks - 1 > 58):
        return None
    if width == 40:
        return [str(freq), 'HT40+' if index % 2 == 0 else 'HT40-']
    centre = 1 + 4 * block * blocks + 2 * (blocks - 1)
    return [str(freq), str(width), str(5950 + 5 * centre)]


def span(args):
    """Lowest and highest frequency a tuned channel covers."""
    freq = int(args[0])
    if args[1] in ('NOHT', 'HT20'):
        return freq - 10, freq + 10
    if args[1] == 'HT40+':
        return freq - 10, freq + 30
    if args[1] == 'HT40-':
        return freq - 30, freq + 10
    width, centre = int(args[1]), int(args[2])
    return centre - width // 2, centre + width // 2


def restore_args(channel):
    if channel['width'] == 20:
        return [str(channel['freq']), 'NOHT' if channel['noht'] else 'HT20']
    return [str(channel['freq']), str(channel['width']), str(channel['center1'])]


def radiotap_frequency(frame):
    """The radiotap channel field's frequency, or None."""
    if len(frame) < 8 or frame[0] != 0:
        return None
    length = int.from_bytes(frame[2:4], 'little')
    present = word = int.from_bytes(frame[4:8], 'little')
    offset = 8
    while word & 0x80000000:
        if offset + 4 > length:
            return None
        word = int.from_bytes(frame[offset:offset + 4], 'little')
        offset += 4
    if not present & 0b1000:
        return None
    if present & 1:
        offset = (offset + 7) & ~7
        offset += 8
    offset += bool(present & 2) + bool(present & 4)
    offset = (offset + 1) & ~1
    if offset + 2 > min(length, len(frame)):
        return None
    return int.from_bytes(frame[offset:offset + 2], 'little')


class PacketListener:
    """Receive check on a monitor interface: did any frame arrive on the tuned channel?"""

    def __init__(self, interface):
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        self.sock.bind((interface, 0))

    def drain(self):
        self.sock.setblocking(False)
        try:
            while True:
                self.sock.recv(4096)
        except (BlockingIOError, InterruptedError):
            pass

    def heard(self, low, high, seconds):
        deadline = time.monotonic() + seconds
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.sock.settimeout(left)
            try:
                frame = self.sock.recv(4096)
            except (socket.timeout, BlockingIOError, InterruptedError):
                return False
            frequency = radiotap_frequency(frame)
            if frequency is not None and low <= frequency <= high:
                return True

    def close(self):
        self.sock.close()


class KernelLog:
    """New kernel records since construction; used to notice a firmware assert we caused."""

    def __init__(self, path='/dev/kmsg'):
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            os.lseek(self.fd, 0, os.SEEK_END)
        except OSError:
            self.fd = None

    def asserts(self, device):
        count = 0
        while self.fd is not None:
            try:
                record = os.read(self.fd, 8192).decode(errors='replace')
            except BrokenPipeError:
                continue
            except (BlockingIOError, OSError):
                break
            if not record:
                break
            if device in record and any(marker in record for marker in ASSERT_MARKERS):
                count += 1
        return count

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# ---------------------------------------------------------------------------- the session lock

@contextmanager
def reserved(system, phy):
    """Hold this phy in the shared resource registry for the duration, or raise Busy.

    The registry also refuses when a process has a packet socket on the phy, which is how a
    capture started over SSH without a reservation is recognised. Without a broker (an older
    image, an unverified board) that same check runs directly."""
    token = None
    try:
        token = system.broker(dict(op='acquire', resources=[phy], owner=OWNER, job='radio-readiness'))['token']
    except wc_resources.BusyError as error:
        raise Busy(str(error))
    except (OSError, ValueError, KeyError, TypeError):
        owners = system.packet_owners([phy])
        if owners:
            raise Busy('Busy: ' + owners[0]['owner'])
    if token is None:
        yield
        return
    try:
        system.broker(dict(op='attach', token=token))
    except (OSError, ValueError):
        try:
            system.broker(dict(op='release', token=token))
        except (OSError, ValueError):
            pass
        yield
        return
    try:
        yield
    finally:
        try:
            system.broker(dict(op='finish', token=token))
        except (OSError, ValueError):
            pass  # the reservation is attached to this process and ends with it


@contextmanager
def monitor_lock(system, seconds=20):
    """Serialise with `wc-monitor create`, which udev runs whenever a wlan interface appears."""
    system.monitor_lock.parent.mkdir(parents=True, exist_ok=True)
    with open(system.monitor_lock, 'a') as handle:
        deadline = system.clock() + seconds
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if system.clock() >= deadline:
                    raise Busy('wc-monitor is still creating interfaces')
                system.sleep(0.25)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def foreign_owners(system, phy):
    own = os.getpid()
    return [o for o in system.packet_owners([phy]) if o.get('pid') != own]


# ---------------------------------------------------------------------------- one radio

def admin_up(system, interface):
    try:
        return bool(int(read(system.sysfs / 'class/net' / interface / 'flags', '0'), 16) & 1)
    except ValueError:
        return False


def intel_op_mode(system):
    """'iwlmld' unless only iwlmvm is loaded: the monitor-UP scan order is iwlmvm's alone."""
    modules = {line.split()[0] for line in read(system.proc / 'modules').splitlines() if line.strip()}
    return 'iwlmvm' if 'iwlmvm' in modules and 'iwlmld' not in modules else 'iwlmld'


def firmware_load(system, phy):
    """Changes whenever the driver registers this phy again or its firmware is loaded again.

    sysfs gives every new node a new inode. A driver load or a card re-add makes a new phy. A
    firmware restart keeps the phy, but the MHI bus drops its channel devices and makes new ones."""
    base = system.sysfs / 'class/ieee80211' / phy
    try:
        nodes = [base.resolve(), *sorted((base / 'device').resolve().glob('mhi*/mhi*'))]
        return ' '.join('%s:%d' % (node.name, node.stat().st_ino) for node in nodes)
    except OSError:
        raise Vanished(phy)


def primeable(print_):
    return print_['driver'].startswith('ath12k') and (print_['vendor_id'], print_['device_id']) in PRIME_DEVICES


def primed(system):
    """{radio key: the firmware load its receiver was last primed for}."""
    try:
        value = json.loads(read(system.primed, '{}'))
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {}


def error(code, detail=''):
    return dict(code=code, detail=str(detail)[:200])


class Radio:
    def __init__(self, system, phy, state):
        self.system, self.phy, self.state = system, phy, state
        self.print = fingerprint(system.sysfs, phy)
        self.key = key(self.print)
        self.errors = []
        self.unlock = 'not-applicable'
        self.prime = None  # stated only for the radios that need it
        self.tuning = 'skipped'
        self.tunable = []
        self.role = 'management' if phy in state['management'] else 'capture'
        self.abandoned = False
        self.learned = None

    def interfaces(self):
        return {name: info for name, info in self.state['iw'].items() if info['phy'] == self.phy}

    def busy_reason(self):
        for name, info in self.interfaces().items():
            if info['type'] != 'monitor' and admin_up(self.system, name):
                return name + ' is up (' + str(info['type']) + ')'
        return None

    # -- regulatory --------------------------------------------------------------

    def needs_unlock(self, inventory, previous):
        if self.print['driver'] != 'iwlwifi':
            return False
        if previous.get('unlock') == 'done' and previous.get('key') == self.key:
            return False
        country = self.state['self_managed'].get(self.phy, ('00', 'unset'))[0]
        states = segment_states(inventory.get('frequencies', []), inventory.get('verified', False))
        six_locked = any(v == 'locked' for k, v in states.items() if k.startswith('6-'))
        return country == '00' or six_locked

    def regulatory_unlock(self, kernel_log):
        system = self.system
        interfaces = self.interfaces()
        monitors = [n for n, i in interfaces.items() if i['type'] == 'monitor']
        managed = next((n for n, i in interfaces.items() if i['type'] == 'managed'), None)
        temporary = None
        monitor_up = self.state['op_mode'] == 'iwlmvm'
        was_up = {name: admin_up(system, name) for name in monitors}
        device = os.path.basename(self.print['bus_path'])
        try:
            for name in monitors:
                system.sh(['ip', 'link', 'set', name, 'up' if monitor_up else 'down'])
            if managed is None:
                temporary = 'wcrr' + self.phy[3:]
                code, _, err = system.sh(['iw', 'phy', self.phy, 'interface', 'add', temporary, 'type', 'managed'])
                if code:
                    self.errors.append(error('REG_SCAN_FAILED', 'temporary managed interface: ' + err.strip()))
                    return 'failed'
                managed = temporary
            code, _, err = system.sh(['ip', 'link', 'set', managed, 'up'])
            if code:
                self.errors.append(error('REG_SCAN_FAILED', managed + ' up: ' + err.strip()))
                return 'failed'
            # `scan trigger`, not `scan`: the unlock needs the beacons, not the results, and a
            # waiting `iw scan` hung in 2 of 12 tries on a BE200, spinning a core (11.5 s CPU in
            # 15 s) until it was killed. Triggered, the country arrives in 3.5-3.8 s (12 of 12).
            general, _, general_err = system.sh(['iw', 'dev', managed, 'scan', 'trigger'], timeout=5)
            self.learned = self.wait_for_country(8.0) if general == 0 else None
            targeted = 0
            if general == 0 and any(f['mhz'] >= 5925 for f in self.state['inventory'][self.phy].get('frequencies', [])):
                # A general scan reaches UNII-5 only; the upper sub-bands are named explicitly.
                targeted, _, _ = system.sh(['iw', 'dev', managed, 'scan', 'trigger', 'freq', *SIX_GHZ_ANCHORS], timeout=5)
                system.sleep(1.5)
                # Read what the scan taught the phy while it still knows: on iwlmld the next raise
                # from all-down restarts the firmware and the country is 00 again.
                self.learned = self.wait_for_country(0.0) or self.learned
        finally:
            if managed:
                system.sh(['ip', 'link', 'set', managed, 'down'])
            if temporary:
                system.sh(['iw', 'dev', temporary, 'del'])
            for name in monitors:
                system.sh(['ip', 'link', 'set', name, 'up' if was_up[name] else 'down'])
        if kernel_log.asserts(device):
            self.errors.append(error('FIRMWARE_ASSERT', 'firmware restarted during the regulatory scan'))
            remember_assert(system, self.key)
            return 'failed'
        self.state['scan_results'][self.phy] = (general, general_err, targeted)
        return 'done'

    def wait_for_country(self, seconds):
        """The country this self-managed phy has learned, waiting up to `seconds` for one."""
        deadline = self.system.clock() + seconds
        while True:
            code, text, _ = self.system.sh(['iw', 'reg', 'get'])
            country = parse_reg(text)[1].get(self.phy, ('00', 'unset'))[0] if code == 0 else '00'
            if country != '00' or self.system.clock() >= deadline:
                return country
            self.system.sleep(0.25)

    def scan_errors(self, country):
        """A scan that failed or learned nothing in time matters only if the phy learned nothing."""
        general, detail, targeted = self.state['scan_results'].get(self.phy, (0, '', 0))
        if country != '00':
            return
        if general in (0, 124):
            self.errors.append(error('REG_SCAN_TIMEOUT', 'no country learned within 8 s of the scan'
                                     if general == 0 else detail.strip()))
        else:
            self.errors.append(error('REG_SCAN_FAILED', detail.strip()))

    # -- receiver prime ----------------------------------------------------------

    def prime_receiver(self, inventory):
        """One managed-mode 5 GHz scan with every monitor on this phy DOWN, then put it all back."""
        system = self.system
        load = firmware_load(system, self.phy)
        code, text, _ = system.sh(['iw', 'dev'])
        if code == 0:  # wc-monitor may have added one since the snapshot
            self.state['iw'] = parse_iw_dev(text)
        interfaces = self.interfaces()
        up = [n for n, i in interfaces.items() if i['type'] == 'monitor' and admin_up(system, n)]
        try:
            problem = self.managed_scan(interfaces, up, inventory)
        finally:
            down = [name for name in up if system.sh(['ip', 'link', 'set', name, 'up'])[0]]
            # A capture that started meanwhile sets its own channel.
            if up and not foreign_owners(system, self.phy):
                for name in up:
                    if interfaces[name]['channel']:
                        system.sh(['iw', 'dev', name, 'set', 'freq', *restore_args(interfaces[name]['channel'])],
                                  timeout=5)
        if firmware_load(system, self.phy) != load:
            self.errors.append(error('FIRMWARE_ASSERT', 'firmware restarted during the receiver prime scan'))
            remember_assert(system, self.key)
            return 'failed'
        if problem or down:
            self.errors.append(error('RECEIVER_PRIME_FAILED', problem or 'could not raise ' + ', '.join(down)))
            self.state['deferred'] = True  # still deaf on 2.4 GHz: look again
            return 'failed'
        _live_write(system, system.primed, json.dumps(dict(primed(system), **{self.key: load})) + '\n')
        return 'done'

    def managed_scan(self, interfaces, monitors, inventory):
        """Scan one 5 GHz channel for PRIME_SECONDS; what went wrong, or None."""
        system = self.system
        enabled = [f['mhz'] for f in inventory.get('frequencies', []) if f['mhz'] >= 5000 and not f['disabled']]
        freq = PRIME_FREQ if PRIME_FREQ in enabled or not enabled else min(enabled)
        managed = next((n for n, i in interfaces.items() if i['type'] == 'managed'), None)
        name = managed or 'wcrr' + self.phy[3:]
        steps = [['ip', 'link', 'set', monitor, 'down'] for monitor in monitors]
        if not managed:
            steps.append(['iw', 'phy', self.phy, 'interface', 'add', name, 'type', 'managed'])
        steps += [['ip', 'link', 'set', name, 'up'], ['iw', 'dev', name, 'scan', 'trigger', 'freq', str(freq)]]
        try:
            for step in steps:
                code, _, err = system.sh(step, timeout=5)
                if code:
                    return ' '.join(step) + ': ' + err.strip()
            system.sleep(PRIME_SECONDS)
        finally:
            system.sh(['ip', 'link', 'set', name, 'down'])  # also ends the scan
            if not managed:
                system.sh(['iw', 'dev', name, 'del'])

    # -- tuning ------------------------------------------------------------------

    def plan(self, inventory):
        """One channel per segment the phy lists, enabled ones first.

        A channel `iw` marks disabled is still tried: on iwlmld a monitor tunes and receives on
        6 GHz while the phy reads country 00 (measured on a BE200)."""
        listed = sorted(inventory.get('frequencies', []), key=lambda f: (f['disabled'], f['mhz']))
        steps = []
        for name, low, high in SEGMENTS:
            candidates = [f['mhz'] for f in listed if low <= f['mhz'] <= high and f['mhz'] != 2484]
            if not candidates:
                continue
            freq = candidates[0]
            for width in WIDTHS[band_of(name)]:
                args = width_args(freq, width)
                if args:
                    steps.append((name, freq, width, args))
        return steps

    def tune(self, inventory, budget):
        system = self.system
        interfaces = self.interfaces()
        if any(i['type'] == 'managed' and admin_up(system, n) for n, i in interfaces.items()):
            raise Busy('a managed interface is up')
        monitor = next((n for n, i in interfaces.items() if i['type'] == 'monitor'), None)
        temporary = None
        if monitor is None:
            if self.print['driver'] in NO_TEMPORARY_INTERFACES:
                return 'skipped'
            if 'monitor' not in inventory.get('modes', []):
                return 'not-supported'
            temporary = monitor = 'wcrrmon' + self.phy[3:]
            code, _, err = system.sh(['iw', 'phy', self.phy, 'interface', 'add', monitor, 'type', 'monitor'])
            if code:
                self.errors.append(error('MONITOR_CREATE_FAILED', err.strip()))
                return 'failed'
        original = interfaces.get(monitor, {}).get('channel')
        was_up = admin_up(system, monitor) if not temporary else False
        listener = None
        results = {}
        outcome = 'done'
        deadline = system.clock() + budget
        try:
            system.sh(['ip', 'link', 'set', monitor, 'up'])
            try:
                listener = system.listener(monitor)
            except OSError:
                listener = None
            segment = None
            for name, freq, width, args in self.plan(inventory):
                if system.clock() >= deadline:
                    outcome = 'partial'
                    break
                if name != segment:
                    segment = name
                    if foreign_owners(system, self.phy):
                        # Its owner now sets the channel; restoring ours would retune a capture.
                        self.abandoned = True
                        raise Busy('a capture started on this radio')
                code, _, _ = system.sh(['iw', 'dev', monitor, 'set', 'freq', *args], timeout=5)
                if code:
                    result = 'refused'
                else:
                    heard = False
                    if listener is not None:
                        listener.drain()
                        low, high = span(args)
                        heard = listener.heard(low, high, 0.25)
                    result = 'verified' if heard else 'accepted'
                results.setdefault(freq, {}).setdefault(result, []).append(width)
        finally:
            if listener is not None:
                listener.close()
            if temporary:
                system.sh(['iw', 'dev', temporary, 'del'])
            elif not self.abandoned:
                if original:
                    system.sh(['iw', 'dev', monitor, 'set', 'freq', *restore_args(original)], timeout=5)
                if not was_up:
                    system.sh(['ip', 'link', 'set', monitor, 'down'])
            self.tunable = [dict(frequency_mhz=freq, widths_mhz=sorted(widths), result=result)
                            for freq in sorted(results) for result in ('verified', 'accepted', 'refused')
                            for widths in [results[freq].get(result)] if widths]
        if results and all(set(r) == {'refused'} for r in results.values()):
            self.errors.append(error('SET_FREQ_REFUSED', 'no channel could be tuned'))
        return outcome

    # -- the whole radio ---------------------------------------------------------

    def examine(self, previous, settings):
        system = self.system
        inventory = self.state['inventory'].get(self.phy, {})
        if not self.print['driver']:
            self.errors.append(error('DRIVER_MISSING', 'no driver is bound to the device'))
            return
        if self.role == 'management':
            return
        needs_prime = primeable(self.print)
        if self.key in asserted(system):
            self.unlock = 'skipped'
            self.prime = 'skipped' if needs_prime else None
            self.errors.append(error('FIRMWARE_ASSERT', 'an earlier check this boot restarted the firmware'))
            return
        reason = self.busy_reason()
        wants_unlock = settings['RADIO_READINESS_UNLOCK'] == 'on' and self.needs_unlock(inventory, previous)
        reuse = (previous.get('key') == self.key and previous.get('tuning') == 'done'
                 and previous.get('regulatory_unlock') == segment_states(
                     inventory.get('frequencies', []), inventory.get('verified', False)))
        wants_tune = settings['RADIO_READINESS_TUNE'] == 'on' and not reuse
        if self.print['driver'] == 'iwlwifi':
            self.unlock = 'done' if previous.get('unlock') == 'done' and previous.get('key') == self.key else \
                ('not-needed' if settings['RADIO_READINESS_UNLOCK'] == 'on' else 'skipped')
        if reuse:
            self.tunable, self.tuning = previous.get('tunable', []), 'done'
        wants_prime = (needs_prime and settings['RADIO_READINESS_PRIME'] == 'on'
                       and (wants_tune or primed(system).get(self.key) != firmware_load(system, self.phy)))
        if needs_prime:
            self.prime = ('failed' if wants_prime else  # until it has run
                          'done' if settings['RADIO_READINESS_PRIME'] == 'on' else 'skipped')
        if not wants_unlock and not wants_prime and not wants_tune:
            return
        if reason:
            self.defer(reason, wants_unlock, wants_tune, wants_prime)
            return
        kernel_log = KernelLog(system.kmsg)
        try:
            with monitor_lock(system), reserved(system, self.phy):
                if wants_unlock:
                    self.unlock = self.regulatory_unlock(kernel_log)
                    if self.unlock == 'failed':
                        return
                    self.refresh()
                    inventory = self.state['inventory'].get(self.phy, {})
                if wants_tune:
                    load = firmware_load(system, self.phy) if needs_prime else None
                    budget = float(settings['RADIO_READINESS_TUNE_BUDGET'])
                    self.tuning = self.tune(inventory, budget)
                    if kernel_log.asserts(os.path.basename(self.print['bus_path'])) or \
                            (needs_prime and firmware_load(system, self.phy) != load):
                        self.errors.append(error('FIRMWARE_ASSERT', 'firmware restarted while tuning'))
                        remember_assert(system, self.key)
                        wants_prime = False
                if wants_prime:  # after the tuning: that is what a prime has to undo
                    self.prime = self.prime_receiver(inventory)
                    wants_prime = False
                # State what is true now, after everything was put back. On iwlmld, raising a
                # monitor after every interface was down restarts the firmware and the learned
                # country is gone again; `tunable` says what still tunes.
                self.refresh()
        except Busy as busy:
            self.defer(str(busy), wants_unlock, wants_tune, wants_prime)
        finally:
            kernel_log.close()

    def defer(self, reason, unlock, tune, prime):
        if unlock:
            self.unlock = 'deferred'
        if prime:
            self.prime = 'deferred'
        if tune:
            self.tuning = 'deferred'
        self.errors.append(error('RADIO_BUSY', reason))
        self.state['deferred'] = True

    def refresh(self):
        """Re-read this phy after its regulatory scan: what is actually enabled now."""
        code, text, _ = self.system.sh(['iw', 'phy', self.phy, 'info'])
        if code == 0:
            self.state['inventory'][self.phy] = dict(self.state['inventory'][self.phy], verified=True,
                                                     **wc_capabilities.parse_phy(text))
        code, text, _ = self.system.sh(['iw', 'reg', 'get'])
        if code == 0:
            self.state['global_reg'], self.state['self_managed'] = parse_reg(text)

    def document(self):
        inventory = self.state['inventory'].get(self.phy, {})
        names = sorted(i for i in inventory.get('interfaces', []) if not i.startswith('wcrr'))
        driver_version, firmware_version = versions(self.system, self.print['driver'], names)
        self_managed = self.phy in self.state['self_managed']
        country, dfs = self.state['self_managed'].get(self.phy, self.state['global_reg'])
        regulatory = dict(country=country, dfs_region=dfs, self_managed=self_managed)
        if self.learned:
            regulatory['learned_country'] = self.learned
        prime = dict(receiver_prime=self.prime) if self.prime else {}
        return dict(
            fingerprint=self.print, phy=self.phy,
            interfaces=[dict(name=n, mode=self.state['iw'].get(n, {}).get('type') or 'unknown') for n in names],
            chip=chip(self.print), driver_version=driver_version, firmware_version=firmware_version,
            regulatory_unlock=segment_states(inventory.get('frequencies', []), inventory.get('verified', False)),
            tunable=self.tunable, errors=self.errors,
            # Additions beyond the v1 fields; readers ignore what they do not know.
            role=self.role, unlock=self.unlock, tuning=self.tuning, **prime,
            regulatory=regulatory)


def _live_write(system, path, text, mode=0o644):
    """The only writer here: tmpfs under /run, written to <name>.tmp, fsynced, renamed.

    Refuses anything outside the live root, so this unit can never wear flash (its systemd
    unit also makes the root and /data read-only)."""
    path = Path(path)
    if not path.parent.resolve().is_relative_to(system.live_root.resolve()):
        raise ValueError('radio readiness writes only live state, not ' + str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o755)  # the SSH login user reads the file without sudo
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def asserted(system):
    return set(read(system.asserted).splitlines())


def remember_assert(system, radio_key):
    _live_write(system, system.asserted, ''.join(k + '\n' for k in sorted(asserted(system) | {radio_key})))


# ---------------------------------------------------------------------------- the file

def facts(document):
    return {k: v for k, v in document.items() if k not in ('generation', 'produced_at')}


def previous_document(system):
    try:
        value = json.loads(system.output.read_text())
        return value if isinstance(value, dict) and value.get('schema') == SCHEMA else {}
    except (OSError, ValueError):
        return {}


def publish(system, document):
    """Atomically replace the file when the facts changed; returns the generation in force."""
    previous = previous_document(system)
    same_boot = previous.get('boot_id') == document['boot_id'] and isinstance(previous.get('generation'), int)
    if same_boot and facts(previous) == facts(document):
        return previous['generation']
    document = dict(document, generation=(previous['generation'] + 1) if same_boot else 1,
                    produced_at=system.now())
    ordered = {k: document[k] for k in ('schema', 'schema_version', 'generation', 'produced_at', 'boot_id',
                                        'status', 'regulatory', 'radios', 'errors')}
    _live_write(system, system.output, json.dumps(ordered, indent=1) + '\n')
    return document['generation']


def regulatory(state, configured, learned=()):
    glob_country, glob_dfs = state['global_reg']
    managed = [v for v in state['self_managed'].values() if v[0] != '00'] + \
        [(country, 'unset') for country in learned if country and country != '00']
    dfs = glob_dfs if glob_dfs != 'unset' or not managed else managed[0][1]
    if configured:
        return dict(country=configured, source='wc-config', dfs_region=dfs)
    if glob_country != '00':
        return dict(country=glob_country, source='driver-default', dfs_region=dfs)
    if managed:
        return dict(country=managed[0][0], source='firmware', dfs_region=dfs)
    return dict(country='00', source='unset', dfs_region='unset')


def snapshot(system):
    """Phy names, inventory, interfaces and regulatory state, read once."""
    management = wc_management.phys(system.sysfs, system.management_marker)
    inventory = {}
    try:
        for radio in wc_capabilities.radio_inventory(system.sysfs, run=system.run, management=set()):
            inventory[radio['resource']] = radio
    except (OSError, subprocess.SubprocessError):
        pass
    _, iw_text, _ = system.sh(['iw', 'dev'])
    _, reg_text, _ = system.sh(['iw', 'reg', 'get'])
    global_reg, self_managed = parse_reg(reg_text)
    return dict(management=management, inventory=inventory, iw=parse_iw_dev(iw_text), global_reg=global_reg,
                self_managed=self_managed, op_mode=intel_op_mode(system), scan_results={}, deferred=False)


def signature(system):
    out = []
    for phy in system.phys():
        try:
            print_ = fingerprint(system.sysfs, phy)
            # Its firmware restarting while we work is a change too: it has to be primed again.
            load = '|' + firmware_load(system, phy) if primeable(print_) else ''
            out.append((phy, key(print_) + load))
        except Vanished:
            continue
    return out


def settle(system, quiet=3.0, limit=20.0):
    """Wait until the set of radios has not changed for `quiet` seconds (a hub brings up three)."""
    started = system.clock()
    last, since = signature(system), system.clock()
    while system.clock() - started < limit and system.clock() - since < quiet:
        system.sleep(0.5)
        current = signature(system)
        if current != last:
            last, since = current, system.clock()
    return last


def one_pass(system, settings, configured):
    boot = system.boot_id()
    state = snapshot(system)
    previous = previous_document(system)
    stated = {r.get('fingerprint') and key(r['fingerprint']): r for r in previous.get('radios', [])} \
        if previous.get('boot_id') == boot else {}
    radios, errors = [], []
    for phy in system.phys():
        try:
            radios.append(Radio(system, phy, state))
        except Vanished:
            continue
    base = dict(schema=SCHEMA, schema_version=SCHEMA_VERSION, boot_id=boot, errors=errors)
    if sorted(r.key for r in radios) != sorted(stated):
        publish(system, dict(base, status='pending', regulatory=regulatory(state, configured),
                             radios=[r.document() for r in radios]))
    work = [r for r in radios if r.role == 'capture' and r.print['driver']]
    if any(r.needs_unlock(state['inventory'].get(r.phy, {}), dict(stated.get(r.key, {}), key=r.key))
           for r in work) and settings['RADIO_READINESS_UNLOCK'] == 'on':
        remaining = float(settings['RADIO_READINESS_BOOT_SETTLE']) - system.uptime()
        if remaining > 0:
            system.sleep(remaining)
    for radio in radios:
        previous_radio = dict(stated.get(radio.key, {}), key=radio.key)
        try:
            radio.examine(previous_radio, settings)
        except Vanished:
            radio.errors.append(error('PHY_VANISHED', 'removed while it was being checked'))
        if radio.phy in state['scan_results']:  # only a scan made in this run is judged
            radio.scan_errors(radio.learned or '00')
    documents = []
    for radio in radios:
        try:
            documents.append(radio.document())
        except OSError:
            continue
    status = 'partial' if any(d['errors'] for d in documents) else 'ready'
    learned = [r.learned for r in radios if r.learned] + \
        [r.get('regulatory', {}).get('learned_country') for r in stated.values()]
    for document in documents:
        prior = stated.get(key(document['fingerprint']), {}).get('regulatory', {}).get('learned_country')
        if prior and 'learned_country' not in document['regulatory']:
            document['regulatory']['learned_country'] = prior
    publish(system, dict(base, status=status, regulatory=regulatory(state, configured, learned), radios=documents))
    return status, state['deferred'], documents


def schedule_retry(system):
    count = int(read(system.retries, '0') or 0)
    if count >= MAX_RETRIES:
        return False
    _live_write(system, system.retries, str(count + 1) + '\n')
    system.sh(['systemctl', '--no-block', 'start', 'wc-radio-readiness-retry.timer'])
    return True


def run(system):
    settings = config(system.defaults)
    configured = wc_settings.configured_country(system.settings)
    started = system.clock()
    status, deferred, documents = 'failed', False, []
    try:
        for _ in range(MAX_PASSES):
            before = settle(system)
            status, deferred, documents = one_pass(system, settings, configured)
            if signature(system) == before:
                break
    except Exception as failure:  # never a failed boot: the failure is stated in the file
        publish(system, dict(schema=SCHEMA, schema_version=SCHEMA_VERSION, boot_id=system.boot_id(),
                             status='failed', regulatory=dict(country='00', source='unset', dfs_region='unset'),
                             radios=[], errors=[error('PRODUCER_FAILED', type(failure).__name__ + ': ' + str(failure))]))
        status = 'failed'
    retry = deferred and schedule_retry(system)
    summary = ', '.join('%s %s unlock=%s%s tuning=%s%s' % (
        d['phy'], d['chip'], d['unlock'], ' prime=' + d['receiver_prime'] if 'receiver_prime' in d else '',
        d['tuning'], ''.join(' ' + e['code'] for e in d['errors'])) for d in documents)
    print('radio readiness: %s in %.1f s%s; %s' % (status, system.clock() - started,
                                                   ' (retry scheduled)' if retry else '', summary or 'no radios'))
    return 0


if __name__ == '__main__':
    sys.exit(run(System()))

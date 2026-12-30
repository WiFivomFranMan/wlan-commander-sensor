#!/usr/bin/env python3
"""The USB gadget script, run against a stand-in /sys, /proc, /etc and /var.

Android names a USB NIC eth%d only when the gadget's host MAC is universally administered, and
stock Android provisions eth* alone; a 02: host MAC leaves some phones with an unprovisioned
usb0. The device MAC formula must not change: computers know the sensors by it.

The stand-in is a plain directory, so it cannot show configfs refusing a write or a removal.
"""
import configparser, hashlib, os, re, shutil, subprocess, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'userpatches/overlay'
SCRIPT = OVERLAY / 'usr/local/sbin/usb-gadget'
AVAHI_DIR = OVERLAY / 'etc/avahi'
UNIFIED_DIR = ROOT / 'packaging/unified'
BASH = next(b for b in ('/opt/homebrew/bin/bash', shutil.which('bash')) if b and Path(b).exists())
LEASE = 'var/lib/systemd/network/dhcp-server-lease/usb0'


def digest(serial, role):
    return hashlib.sha256(f'{serial}-{role}'.encode()).hexdigest()


def pairs(text):
    return [text[i:i + 2] for i in range(0, len(text), 2)]


class Board:
    """One stand-in system; `log` holds the external commands the script ran, in order."""

    def __init__(self, case, serial='unit-a', udcs=(('fe500000.usb', 'high-speed'),)):
        self.root = Path(tempfile.mkdtemp())
        case.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for name in ('sys/class/udc', 'sys/kernel/config/usb_gadget', 'proc/device-tree', 'etc',
                     Path(LEASE).parent, 'bin'):
            (self.root / name).mkdir(parents=True)
        (self.root / 'proc/device-tree/serial-number').write_bytes(serial.encode() + b'\0')
        (self.root / LEASE).write_text('lease')
        for name, speed in udcs:
            self.plug(name, speed)
        self.log = self.root / 'log'
        for name in ('modprobe', 'mountpoint', 'mount', 'sleep'):
            stub = self.root / 'bin' / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n')
            stub.chmod(0o755)
        self.script = self.root / 'usb-gadget'
        self.script.write_text(re.sub(r'(?<![\w}])/(?=(?:sys|proc|etc|var)/)', f'{self.root}/', SCRIPT.read_text()))
        self.gadget = self.root / 'sys/kernel/config/usb_gadget/wlan-commander'

    def plug(self, name, speed):
        (self.root / 'sys/class/udc' / name).mkdir()
        (self.root / 'sys/class/udc' / name / 'maximum_speed').write_text(speed + '\n')

    def unplug(self, name):
        shutil.rmtree(self.root / 'sys/class/udc' / name)

    def run(self, *args):
        self.log.write_text('')
        env = dict(PATH=f'{self.root}/bin:' + os.environ['PATH'], LC_ALL='C')
        return subprocess.run([BASH, str(self.script), *args], env=env, capture_output=True, text=True)

    def read(self, name):
        return (self.gadget / name).read_text().strip()


class Gadget(unittest.TestCase):
    def start(self, board, *args):
        result = board.run(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_descriptors(self):
        board = Board(self)
        self.start(board)
        expected = {
            'idVendor': '0x2207', 'idProduct': '0x0019', 'bcdUSB': '0x0200', 'bcdDevice': '0x0310',
            'bDeviceClass': '0xef', 'bDeviceSubClass': '0x02', 'bDeviceProtocol': '0x01',
            'max_speed': 'super-speed', 'configs/c.1/MaxPower': '500',
            'strings/0x409/manufacturer': 'WLAN Commander', 'strings/0x409/product': 'Unified Sensor',
            'strings/0x409/serialnumber': 'unit-a',
            'configs/c.1/strings/0x409/configuration': 'USB Ethernet', 'UDC': 'fe500000.usb',
        }
        self.assertEqual({name: board.read(name) for name in expected}, expected)
        self.assertEqual([p.name for p in (board.gadget / 'functions').iterdir()], ['ncm.usb0'])
        self.assertEqual((board.gadget / 'configs/c.1/ncm.usb0').resolve(),
                         (board.gadget / 'functions/ncm.usb0').resolve())

    def test_macs(self):
        hosts = set()
        serials = [f'serial-{n:04x}' for n in range(24)] + ['0000000000000000', 'a7f3c1e2b4d5']
        for serial in serials:
            board = Board(self, serial=serial)
            self.start(board)
            host, dev = board.read('functions/ncm.usb0/host_addr'), board.read('functions/ncm.usb0/dev_addr')
            self.assertEqual(dev, ':'.join(['02', *pairs(digest(serial, 'dev')[:10])]))
            first, *rest = pairs(digest(serial, 'host')[:12])
            self.assertEqual(host, ':'.join([f'{int(first, 16) & 0xfc:02x}', *rest]))
            hosts.add(host)
        self.assertEqual(len(hosts), len(serials))

    def test_serial_fallbacks(self):
        board = Board(self)
        (board.root / 'proc/device-tree/serial-number').unlink()
        (board.root / 'proc/cpuinfo').write_text('processor\t: 0\nSerial\t\t: 10000000abcd\n')
        self.start(board)
        self.assertEqual(board.read('strings/0x409/serialnumber'), '10000000abcd')
        board = Board(self, serial='')
        (board.root / 'proc/cpuinfo').write_text('processor\t: 0\n')
        (board.root / 'etc/machine-id').write_text('feedface\n')
        self.start(board)
        self.assertEqual(board.read('strings/0x409/serialnumber'), 'feedface')
        board = Board(self, serial='')
        self.start(board)
        self.assertEqual(board.read('strings/0x409/serialnumber'), '0' * 16)

    def test_no_controller_is_not_an_error(self):
        board = Board(self, udcs=())
        self.assertTrue(self.start(board).stderr.strip())
        self.assertFalse(board.gadget.exists())
        self.assertTrue((board.root / LEASE).exists())

    def test_already_bound_is_left_alone(self):
        board = Board(self)
        self.start(board)
        (board.root / LEASE).write_text('lease')
        # Any rewrite of the live gadget would replace this marker.
        (board.gadget / 'strings/0x409/product').write_text('live')
        self.start(board, 'start')
        self.assertEqual(board.read('strings/0x409/product'), 'live')
        self.assertNotIn('sleep', board.log.read_text())
        self.assertFalse((board.root / LEASE).exists())

    def test_follows_the_fastest_controller_without_rewriting_a_linked_function(self):
        board = Board(self, udcs=(('4100000.usb', 'high-speed'),))
        self.start(board)
        for name in ('host_addr', 'dev_addr'):   # the kernel answers EBUSY once linked
            (board.gadget / 'functions/ncm.usb0' / name).write_text('linked')
        board.plug('6a00000.usb', 'super-speed-plus')
        self.start(board)
        self.assertEqual(board.read('UDC'), '6a00000.usb')
        self.assertIn('sleep 2', board.log.read_text())
        board.unplug('6a00000.usb')
        self.start(board)
        self.assertEqual(board.read('UDC'), '4100000.usb')
        self.assertEqual({board.read('functions/ncm.usb0/' + n) for n in ('host_addr', 'dev_addr')}, {'linked'})

    def test_controller_choice_ignores_name_order_except_on_a_tie(self):
        for udcs, chosen in (((('a.usb', 'super-speed'), ('b.usb', 'high-speed'), ('c.usb', 'full-speed')), 'a.usb'),
                             ((('a.usb', 'full-speed'), ('b.usb', 'super-speed-plus'), ('c.usb', 'super-speed')), 'b.usb'),
                             ((('a.usb', 'UNKNOWN'), ('b.usb', 'full-speed')), 'b.usb'),
                             ((('a.usb', 'high-speed'), ('b.usb', 'high-speed')), 'a.usb')):
            board = Board(self, udcs=udcs)
            self.start(board)
            self.assertEqual(board.read('UDC'), chosen, udcs)

    def test_stop_restart_and_usage(self):
        board = Board(self)
        self.start(board, 'stop')
        self.start(board)
        self.start(board, 'stop')
        self.assertFalse(os.path.lexists(board.gadget / 'configs/c.1/ncm.usb0'))
        self.start(board, 'restart')
        self.assertEqual(board.read('UDC'), 'fe500000.usb')
        result = board.run('reload')
        self.assertEqual(result.returncode, 1)
        self.assertIn('restart', result.stderr)

    def test_image_gate_text(self):
        text = SCRIPT.read_text()
        self.assertEqual(text.count('echo 500 > configs/c.1/MaxPower'), 1)
        self.assertIsNone(re.search(r'^[^#]*functions/acm\.', text, re.M))
        for old in ('nanopi-zero2', 'FriendlyElec'):
            self.assertNotIn(old, text)


class Networks(unittest.TestCase):
    def load(self, name):
        parser = configparser.ConfigParser(delimiters=('=',), comment_prefixes=('#',), interpolation=None)
        parser.optionxform = str
        parser.read_string((OVERLAY / 'etc/systemd/network' / name).read_text())
        return parser

    def test_ethernet(self):
        net = self.load('10-ethernet.network')
        self.assertEqual(sorted(net['Match']['Name'].split()), ['en*', 'eth*'])
        self.assertIn(net['Network']['DHCP'], ('yes', 'true'))
        self.assertIn(net['Link']['RequiredForOnline'], ('no', 'false'))

    def test_usb(self):
        net = self.load('20-usb0.network')
        self.assertEqual(net['Match']['Name'], 'usb0')
        self.assertIn('\nAddress=198.18.42.1/24\n', (OVERLAY / 'etc/systemd/network/20-usb0.network').read_text())
        self.assertEqual((net['DHCPServer']['PoolOffset'], net['DHCPServer']['PoolSize']), ('9', '11'))
        off, on = ('no', 'false'), ('yes', 'true')
        for section, key, allowed in (('Link', 'RequiredForOnline', off), ('Network', 'ConfigureWithoutCarrier', on),
                                      ('Network', 'DHCPServer', on), ('Network', 'IPv6AcceptRA', off),
                                      ('Network', 'LinkLocalAddressing', off), ('DHCPServer', 'EmitDNS', off),
                                      ('DHCPServer', 'EmitRouter', off)):
            self.assertIn(net[section][key], allowed, key)


class AvahiTemplates(unittest.TestCase):
    def test_no_unexpanded_model_or_version_placeholders(self):
        checked = 0
        if AVAHI_DIR.exists():
            for path in sorted(AVAHI_DIR.rglob('*.service')):
                text = path.read_text()
                checked += 1
                self.assertNotIn('@MODEL@', text, path)
                self.assertNotIn('@VERSION@', text, path)
        for path in [UNIFIED_DIR / 'install-runtime.py', *sorted((UNIFIED_DIR / 'recovery').glob('*.xml'))]:
            text = path.read_text()
            checked += 1
            self.assertNotIn('@MODEL@', text, path)
            self.assertNotIn('@VERSION@', text, path)
        self.assertGreaterEqual(checked, 1)


if __name__ == '__main__':
    unittest.main()

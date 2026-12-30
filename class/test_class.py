#!/usr/bin/env python3
"""The class material against the made-up capture. Needs tshark (Wireshark) for two of the tests."""
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE / '01-saved-capture'))
import mytool


def load(name, path):
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Capture(unittest.TestCase):
    capture = HERE / '01-saved-capture/clinic.pcap'

    def test_the_capture_is_exactly_what_its_maker_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run([sys.executable, str(HERE / '01-saved-capture/make-clinic.py'), temp + '/again.pcap'], check=True, capture_output=True)
            self.assertEqual(Path(temp, 'again.pcap').read_bytes(), self.capture.read_bytes())

    @unittest.skipUnless(shutil.which('tshark'), 'tshark is not installed')
    def test_the_tool_gives_the_right_answers(self):
        rows = {row['name']: row for row in mytool.read(str(self.capture))}
        self.assertEqual({name: (row['beacons'], row['channel'], row['dbm'], row['security']) for name, row in rows.items()}, {
            'WLPC-LAB-A': (585, 36, -47, 'WPA2'), 'WLPC-LAB-B': (585, 3, -58, 'WPA2'), 'WLPC-LAB-C': (585, 36, -63, 'open')})

    @unittest.skipUnless(shutil.which('tshark'), 'tshark is not installed')
    def test_the_percentages_of_part_3_are_right(self):
        def count(*look):
            return len(subprocess.run(['tshark', '-r', str(self.capture), *look], capture_output=True, text=True, check=True).stdout.splitlines())
        every, data, again = count(), count('-Y', 'wlan.fc.type == 2'), count('-Y', 'wlan.fc.type == 2 && wlan.fc.retry == 1')
        self.assertEqual((every, data, again, count('-Y', 'wlan.fc.retry == 1')), (3819, 1171, 339, 339))
        managed = count('-Y', 'wlan.fc.type != 1')
        answers = (HERE / '01-saved-capture/answers.md').read_text()
        for whole in (every, data, managed):
            self.assertIn(f'{again / whole:.1%}'.replace('%', ' %'), answers)
            self.assertIn(f'{whole:,}', answers)

    @unittest.skipUnless(shutil.which('tshark'), 'tshark is not installed')
    def test_old_networks_are_not_called_open(self):
        data = self.capture.read_bytes()
        place, beacon = 24, None
        while beacon is None:                    # the first beacon of WLPC-LAB-C, which is open
            size = struct.unpack('<I', data[place + 8:place + 12])[0]
            packet, place = data[place + 16:place + 16 + size], place + 16 + size
            if b'WLPC-LAB-C' in packet:
                beacon = packet
        start = struct.unpack('<H', beacon[2:4])[0]                   # behind the radio's own notes
        def variant(number, privacy, extra=b''):
            frame = bytearray(beacon[start:-4] + extra)
            frame[15] = frame[21] = number                            # another address
            frame[34] = frame[34] & 0xef | (0x10 if privacy else 0)
            return beacon[:start] + frame + struct.pack('<I', zlib.crc32(frame))
        def wpa(kind):
            return bytes.fromhex('dd16 0050f201 0100 0050f202 0100 0050f202 0100 0050f2') + bytes([kind])
        rsn = bytes.fromhex('3014 0100 000fac04 0100 000fac04 0100 000fac02 0000')
        packets = [variant(1, False), variant(2, True), variant(3, True, wpa(2)), variant(4, True, wpa(1)), variant(5, True, rsn + wpa(2))]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, 'old.pcap')
            path.write_bytes(data[:24] + b''.join(struct.pack('<IIII', 1, i, len(p), len(p)) + p for i, p in enumerate(packets)))
            found = {row['address'][-1]: row['security'] for row in mytool.read(str(path))}
        self.assertEqual(found, {'1': 'open', '2': 'WEP', '3': 'WPA', '4': 'WPA-Enterprise', '5': 'WPA2'})

    @unittest.skipUnless(shutil.which('tshark'), 'tshark is not installed')
    def test_the_trap_is_in_the_capture(self):
        done = subprocess.run(['tshark', '-r', str(self.capture), '-Y', 'wlan.ssid == "WLPC-LAB-A"'], capture_output=True, text=True, check=True)
        self.assertEqual(len(done.stdout.splitlines()), 600)


class Laptop(unittest.TestCase):
    def test_a_mac_without_apples_tools_has_no_git(self):
        with tempfile.TemporaryDirectory() as temp:
            def git(tools):
                for name, text in (('uname', '[ "$1" = -s ] && echo Darwin || echo arm64'), ('xcode-select', f'exit {0 if tools else 2}')):
                    Path(temp, name).write_text('#!/bin/sh\n' + text + '\n')
                    Path(temp, name).chmod(0o755)
                done = subprocess.run(['/bin/sh', str(HERE / 'check/check-laptop.sh')], capture_output=True, text=True,
                                      env={'PATH': temp + ':/usr/bin:/bin', 'HOME': temp})
                return 'git is missing' not in done.stdout
            self.assertFalse(git(False))
            if Path('/usr/bin/git').exists():
                self.assertTrue(git(True))


    def test_the_old_gemini_command_alone_is_work_to_do_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as temp:
            for name, good in (('gemini', False), ('agy', True)):
                Path(temp, name).write_text('#!/bin/sh\n')
                Path(temp, name).chmod(0o755)
                done = subprocess.run(['/bin/sh', str(HERE / 'check/check-laptop.sh')], capture_output=True, text=True,
                                      env={'PATH': temp + ':/usr/bin:/bin', 'HOME': temp})
                self.assertEqual('AI on this laptop: agy' in done.stdout, good, done.stdout)
                self.assertEqual('only the old gemini' in done.stdout, not good, done.stdout)
                self.assertNotIn('AI on this laptop: gemini', done.stdout)
                self.assertEqual('Open a new terminal window' in done.stdout, ' 0 to do.' not in done.stdout)

    def test_a_pcapai_older_than_the_class_is_work_to_do(self):
        with tempfile.TemporaryDirectory() as temp:
            program = Path(temp, 'pcapai')
            for says, good in (('pcapai 1.0.41 (stable)', False), ('pcapai 27.0.9', False), ('pcapai 27.1.0 (stable)', True), ('pcapai 27.10.2 (beta)', True), ('', False)):
                program.write_text(f"#!/bin/sh\necho '{says}'\n")
                program.chmod(0o755)
                done = subprocess.run(['/bin/sh', str(HERE / 'check/check-laptop.sh')], capture_output=True, text=True,
                                      env={'PATH': '/usr/bin:/bin', 'HOME': temp, 'PCAPAI': str(program)})
                self.assertEqual('OK    PCAPAI: ' + says in done.stdout, good, says)
                self.assertEqual('too old for the class' in done.stdout, not good, says)


class Page(unittest.TestCase):
    capture = HERE / '01-saved-capture/clinic.pcap'

    def test_it_finds_the_practice_capture_in_the_repository_and_beside_itself(self):
        with tempfile.TemporaryDirectory() as temp:
            for source in ('03-service/page.py', 'page-red.py'):
                place = Path(temp, source.replace('/', '-').removesuffix('.py'), '03-service')
                shutil.copytree(HERE / '01-saved-capture', place.parent / '01-saved-capture')
                place.mkdir()
                shutil.copy(HERE / source, place / 'page.py')
                self.assertEqual(load('page', place / 'page.py').CAPTURE.resolve(), (place.parent / '01-saved-capture/clinic.pcap').resolve())
                shutil.copy(self.capture, place)
                self.assertEqual(load('page', place / 'page.py').CAPTURE.resolve(), (place / 'clinic.pcap').resolve())


class Sheet(unittest.TestCase):
    """commands.txt, and the files a student copies from here."""
    lines = (HERE / 'commands.txt').read_text().splitlines()

    def test_every_file_it_names_is_there(self):
        named = {word for line in self.lines for word in line.split() if word.startswith('class/')}
        self.assertGreater(len(named), 6)
        for name in named:
            self.assertTrue((ROOT / name.rstrip('.,')).exists(), name)

    def test_the_lines_for_the_sensor_are_those_of_the_class_text(self):
        text = (HERE / 'README.md').read_text()
        for line in self.lines:
            if line.startswith(('ssh sensor', 'scp ', 'mkdir ../', 'cp ', 'cd ../day2')):
                self.assertIn(line, text)

    @unittest.skipUnless(shutil.which('tshark'), 'tshark is not installed')
    def test_its_filters_give_the_numbers_of_the_answer_sheet(self):
        filters = [line.split('"')[1] for line in self.lines if line.startswith('pcapai filter')]
        counts = [len(subprocess.run(['tshark', '-r', str(HERE / '01-saved-capture/clinic.pcap'), '-Y', f], capture_output=True, text=True,
                                     check=True).stdout.splitlines()) for f in filters]
        self.assertEqual(counts, [3819, 1171, 339, 717, 313, 24])

    def test_the_finished_change_is_one_line_and_turns_one_network_red(self):
        old, new = ((HERE / name).read_text().splitlines() for name in ('03-service/page.py', 'page-red.py'))
        self.assertEqual((len(old), sum(a != b for a, b in zip(old, new))), (len(new), 1))
        page = load('page_red', HERE / 'page-red.py')
        page.rows = lambda: [dict(name=n, channel=c, dbm=-50, beacons=1, security='WPA2') for n, c in (('LAB-A', 36), ('LAB-B', 3), ('LAB-C', 6))]
        red = [line for line in page.page().split('<tr')[1:] if 'background:#e5484d' in line]
        self.assertEqual(len(red), 1)
        self.assertIn('LAB-B', red[0])

    def test_the_weak_room_of_the_survey(self):
        with zipfile.ZipFile(HERE / 'class-floor.openintent.zip') as packed:
            floor = json.loads(packed.read('openintent.json'))['floorplans'][0]
        walk = floor['survey_paths'][0]
        scale = floor['dimensions'][0]['width'] / floor['dimensions'][1]['width']
        best = {}
        for reading in walk['x_pcapai']['measured_rssi']:
            best[reading['t_ns']] = max(best.get(reading['t_ns'], -200), reading['rssi_dbm'])
        places = [p['coordinate']['coordinate_xyz'] for p in walk['path_points']]
        self.assertEqual(len(places), len(best))
        weak = [(p['x'] / scale, p['y'] / scale) for p, (_, dbm) in zip(places, sorted(best.items())) if dbm < -67]
        self.assertEqual(len(weak), 21)
        self.assertTrue(all(22 <= x <= 30 and 9 <= y <= 15 for x, y in weak), weak)        # the walls of Room 6, in metres


class Table(unittest.TestCase):
    def test_security(self):
        self.assertEqual([mytool.security(*fields) for fields in (('', '', '0'), ('', '', 'False'), ('', '', ''), ('', '', '1'), ('', '', 'True'),
                          ('', '0x0050f202', '1'), ('', '5304833', '1'), ('2', '0x0050f202', '1'), ('8', '', '1'), ('99', '', '1'))],
                         ['open', 'open', 'open', 'WEP', 'WEP', 'WPA', 'WPA-Enterprise', 'WPA2', 'WPA3', 'type 99'])

    def test_names(self):
        self.assertEqual(mytool.name_of('4c6162'), 'Lab')
        self.assertEqual(mytool.name_of('0000'), '(hidden)')
        self.assertEqual(mytool.name_of('1b5b324a'), '?[2J')        # a name that would clear the screen

    def test_channels(self):
        self.assertEqual([mytool.channel(m) for m in (2412, 2422, 2484, 5180, 5825, 5955, 6135)], [1, 3, 14, 36, 165, 1, 37])


class Try(unittest.TestCase):
    """wc-try, in a pretend sensor. The real thing restarts a service, so that part is replaced here."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tool = load('wc_try', HERE / 'change-the-sensor/wc-try')
        self.tool.KEPT, self.answers = self.root / 'kept', []
        self.tool.version = lambda: '9.9'
        self.tool.restart = lambda: self.answers.pop(0) if self.answers else None
        self.target = self.root / 'wc_portal.py'
        self.target.write_text('original = 1\n')
        self.table = {'version': '9.9', 'files': {'wc_portal.py': {
            'path': str(self.target), 'sha256': hashlib.sha256(b'original = 1\n').hexdigest()}}}
        self.mine = self.root / 'mine/wc_portal.py'
        self.mine.parent.mkdir()

    def use(self, text):
        self.mine.write_text(text)
        return self.tool.use([self.mine], self.table)

    def test_use_twice_then_undo_returns_the_original(self):
        self.assertEqual(self.use('mine = 1\n'), 0)
        self.assertEqual(self.use('mine = 2\n'), 0)
        self.assertEqual(self.target.read_text(), 'mine = 2\n')
        record = self.tool.changed()
        self.tool.put_back(record, list(record))
        self.assertEqual(self.target.read_text(), 'original = 1\n')
        self.assertEqual(self.tool.changed(), {})

    def test_a_file_that_breaks_the_page_goes_back_by_itself(self):
        self.answers = ['it crashed']
        self.assertEqual(self.use('mine = 1\n'), 1)
        self.assertEqual(self.target.read_text(), 'original = 1\n')
        self.assertEqual(self.tool.changed(), {})

    def test_a_broken_second_version_goes_back_to_the_first(self):
        self.use('mine = 1\n')
        self.answers = ['it crashed']
        self.assertEqual(self.use('mine = 2\n'), 1)
        self.assertEqual(self.target.read_text(), 'mine = 1\n')
        self.assertEqual(self.use('mine = 3\n'), 0)

    def test_what_it_refuses(self):
        for text, words in (('def (\n', 'line 1'),):
            with self.assertRaisesRegex(SystemExit, words):
                self.use(text)
        self.target.write_text('another version\n')
        with self.assertRaisesRegex(SystemExit, 'not the one these sources started from'):
            self.use('mine = 1\n')
        self.tool.version = lambda: '9.10'
        with self.assertRaisesRegex(SystemExit, 'runs 9.10'):
            self.use('mine = 1\n')
        self.assertEqual(self.target.read_text(), 'another version\n')

    def test_undo_leaves_a_newer_sensor_alone(self):
        self.use('mine = 1\n')
        self.target.write_text('from an update\n')
        record = self.tool.changed()
        self.tool.put_back(record, list(record))
        self.assertEqual(self.target.read_text(), 'from an update\n')

    def test_the_list_holds_nothing_the_sensor_needs_to_start(self):
        runtime = ROOT / 'packaging/unified/runtime'
        table = json.loads((HERE / 'change-the-sensor/files.json').read_text())
        for name in table['files']:
            if not name.endswith('.py'):
                continue
            for user in [*runtime.iterdir(), *(ROOT / 'userpatches/overlay').rglob('*')]:
                if not user.is_file() or user.name in (name, 'wc-portal.service', *table['files']):
                    continue
                self.assertNotRegex(user.read_text(errors='replace'), rf'(?m)^\s*(import|from) {name[:-3]}\b', user.name)


if __name__ == '__main__':
    unittest.main()

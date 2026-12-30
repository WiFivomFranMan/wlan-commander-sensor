"""The plug is pulled while a capture runs: what was recorded comes back as a normal capture, and nothing readable is ever deleted."""
import os
import pathlib
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_capture as capture  # noqa: E402
import wc_console  # noqa: E402
import wc_results as results  # noqa: E402

HEAD = struct.pack('<IHHiIII', 0xa1b2c3d4, 2, 4, 0, 0, 262144, 127)
PACKET = struct.pack('<4I', 1798464031, 5, 100, 100) + b'p' * 100
RUN, OTHER = 'a' * 32, 'b' * 32
# Writes packets unbuffered and in uneven pieces, until it is killed.
WRITER = f'''import sys, time
with open(sys.argv[1], 'wb', 0) as f:
    f.write({HEAD!r}); data = {PACKET!r} * 50; print('on', flush=True)
    while True:
        f.write(data[:3333]); f.write(data[3333:]); time.sleep(.0002)'''


class PowerLoss(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.folder.name).resolve()
        self.spool, self.tools = base / 'spool', base / 'tools'
        self.spool.mkdir()
        self.free = 10 ** 11
        self.tasks = [patch.object(capture, 'SPOOL', self.spool), patch.object(results, 'TOOLS', self.tools), patch.object(results, 'ROOT', base / 'console'), patch.object(results, 'RUNTIME', base / 'run'),
                      patch.object(capture.shutil, 'disk_usage', side_effect=lambda _: types.SimpleNamespace(free=self.free))]
        for one in self.tasks:
            one.start()

    def tearDown(self):
        for one in reversed(self.tasks):
            one.stop()
        self.folder.cleanup()

    def left(self, name, files, run=None):
        folder = self.spool / name
        folder.mkdir()
        for file, data in files.items():
            (folder / file).write_bytes(data)
        if run:
            results.create('capture', {'interface': 'wlan0', 'frequency': 5180}, 'running', run)
        return folder

    def start(self):
        """What the sensor does when it starts."""
        capture.set_aside()
        results.reconcile()
        capture.save_leftovers()
        return results.listing()

    def saved(self, run=RUN):
        return {path.name: path.read_bytes() for path in (self.tools / 'capture/runs' / run).glob('*')}

    def test_pulled_in_the_middle_of_a_write(self):
        folder = self.left(f'run-{RUN}-x', {}, RUN)
        writer = subprocess.Popen([sys.executable, '-c', WRITER, str(folder / 'capture.pcap0')], stdout=subprocess.PIPE)
        writer.stdout.readline()
        time.sleep(.3)
        writer.send_signal(signal.SIGKILL)
        writer.wait()
        writer.stdout.close()
        with (folder / 'capture.pcap0').open('ab') as stream:
            stream.write(PACKET[:61])                       # half a packet at the end, whatever the kill hit
        raw = (folder / 'capture.pcap0').read_bytes()
        listing = self.start()
        run, file = listing['runs'][0], listing['artifacts'][0]
        whole = (len(raw) - 24) // len(PACKET)
        self.assertEqual(self.saved(), {'capture.pcap0': raw[:24 + whole * len(PACKET)]})
        self.assertGreater(whole, 100)
        self.assertEqual((run['id'], run['state'], run['metadata']['result']), (RUN, 'stopped', {'cut_off': True, 'packets': whole}))
        self.assertEqual((run['metadata']['frequency'], file['run_id']), (5180, RUN))
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_two_leftovers_at_once_and_one_from_an_older_version(self):
        self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET * 2, 'capture.pcap1': HEAD + PACKET}, RUN)
        self.left(f'run-{OTHER}-y', {'capture.pcap0': HEAD + PACKET * 3}, OTHER)
        old = self.left('run-k3j2h1g9', {'capture.pcap0': HEAD + PACKET * 4})       # up to 2.1.62 the folder did not name its run
        os.utime(old / 'capture.pcap0', (1700000000, 1700000000))
        runs = self.start()['runs']
        self.assertEqual([run['metadata']['result']['packets'] for run in runs if run['id'] in (RUN, OTHER)], [3, 3])
        self.assertEqual(set(self.saved()), {'capture.pcap0', 'capture.pcap1'})
        self.assertEqual((runs[-1]['created'], runs[-1]['metadata']['result']), (1700000000, {'cut_off': True, 'packets': 4}))
        self.assertEqual((len(runs), list(self.spool.iterdir())), (3, []))

    def test_a_full_card_deletes_nothing_says_so_and_the_next_start_saves_it(self):
        for name, run in ((f'run-{RUN}-x', RUN), ('run-k3j2h1g9', None)):
            self.left(name, {'capture.pcap0': HEAD + PACKET * 2}, run)
        self.free = capture.KEEP_FREE + 10
        for _ in range(2):      # nor does a second start in the same state make a second entry
            listing = self.start()
            self.assertEqual([run['metadata']['result'] for run in listing['runs']], [{'cut_off': True, 'waiting_bytes': 256}] * 2)
            self.assertEqual((listing['artifacts'], len(list(self.spool.glob('left-*/capture.pcap0')))), ([], 2))
        self.free = 10 ** 11
        listing = self.start()
        self.assertEqual([run['metadata']['result'] for run in listing['runs']], [{'cut_off': True, 'packets': 2}] * 2)
        self.assertEqual((len(listing['artifacts']), list(self.spool.iterdir())), (2, []))

    def test_a_running_capture_is_never_touched(self):
        capture.set_aside()
        busy = self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET}, RUN)     # started after the sensor did
        capture.save_leftovers()
        self.assertTrue((busy / 'capture.pcap0').exists())
        self.assertEqual(results.listing()['runs'][0]['state'], 'running')

    def test_only_empty_or_unreadable_rests_go(self):
        zeros = HEAD + b'\0' * 4096                          # what a file system may leave of blocks never written
        self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD, 'capture.pcap1': b'', 'capture.pcap2': b'no capture at all, only text', 'capture.pcap3': zeros}, RUN)
        listing = self.start()
        self.assertEqual((listing['artifacts'], listing['runs'][0]['state'], list(self.spool.iterdir())), ([], 'failed', []))

    def test_what_cannot_be_copied_stays(self):
        folder = self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET, 'other-name': HEAD + PACKET}, RUN)
        with patch.object(sys, 'stderr'):
            self.start()
        left = self.spool / folder.name.replace('run-', 'left-')
        self.assertEqual({path.name for path in left.iterdir()}, {'capture.pcap0', 'other-name'})

    def test_power_lost_again_while_saving_or_after_it(self):
        self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET * 2}, RUN)
        with patch.object(capture.shutil, 'rmtree'):         # everything done, but nothing cleared
            self.start()
        self.assertTrue(list(self.spool.glob('saving-*')))
        listing = self.start()
        self.assertEqual((len(listing['artifacts']), set(self.saved()), list(self.spool.iterdir())), (1, {'capture.pcap0'}, []))

    def test_a_file_that_is_there_is_never_replaced(self):
        kept = self.tools / 'capture/runs' / RUN
        kept.mkdir(parents=True)
        (kept / 'capture.pcap0').write_bytes(b'half of it')     # the plug was pulled while a finished capture was being copied
        self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET}, RUN)
        self.start()
        self.assertEqual(self.saved(), {'capture.pcap0': b'half of it', 'rest-capture.pcap0': HEAD + PACKET})

    def test_links_are_not_followed(self):
        secret = self.spool.parent / 'secret'
        secret.write_bytes(HEAD + PACKET)
        folder = self.left(f'run-{RUN}-x', {}, RUN)
        (folder / 'capture.pcap0').symlink_to(secret)
        (self.spool / 'run-link').symlink_to(self.spool.parent)
        self.assertEqual(self.start()['artifacts'], [])
        self.assertTrue(secret.exists() and self.tools.parent.exists())

    def boot(self, orb=None):
        """wc_console boot as systemd runs it; returns what it asked systemd for."""
        with patch.object(wc_console.subprocess, 'run') as asked, patch.object(wc_console.wc_orb, 'boot', side_effect=orb), \
                patch.object(wc_console, 'CONFIG', self.spool.parent), patch.object(results, 'retire_health'), patch.object(sys, 'stderr'):
            try:
                wc_console.boot()
            except RuntimeError:        # a failed step makes the unit fail, and the sampler starts it again
                pass
        return [call[0][0][-1] for call in asked.call_args_list]

    def test_a_start_unit_that_runs_again_leaves_a_running_capture_alone(self):
        self.left(f'run-{OTHER}-y', {'capture.pcap0': HEAD + PACKET}, OTHER)
        self.assertEqual(self.boot(orb=OSError('Orb is broken')), ['save-captures'])
        self.assertEqual([run['state'] for run in results.listing()['runs']], ['failed'])
        live = self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET}, RUN)     # the owner starts one
        for _ in range(3):
            self.assertEqual(self.boot(orb=OSError('Orb is broken')), [])
            capture.save_leftovers()
        self.assertTrue((live / 'capture.pcap0').exists())
        self.assertEqual({run['id']: run['state'] for run in results.listing()['runs']}, {RUN: 'running', OTHER: 'stopped'})
        (results.RUNTIME / 'started').unlink()      # the plug is pulled: /run is empty at the next start
        self.assertEqual(self.boot(), ['save-captures'])
        capture.save_leftovers()
        self.assertEqual({run['id']: run['state'] for run in results.listing()['runs']}, {RUN: 'stopped', OTHER: 'stopped'})

    def test_without_a_mark_nothing_is_taken_for_a_leftover(self):
        live = self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET}, RUN)
        results.RUNTIME.write_text('not a folder')
        self.assertEqual(self.boot(), [])
        self.assertTrue(live.exists())
        self.assertEqual(results.listing()['runs'][0]['state'], 'running')

    def test_the_start_only_renames_and_a_problem_does_not_stop_it(self):
        self.left(f'run-{RUN}-x', {'capture.pcap0': HEAD + PACKET}, RUN)
        with patch.object(wc_console.subprocess, 'run', side_effect=OSError('no systemd here')) as asked, patch.object(wc_console.wc_orb, 'boot'), \
                patch.object(wc_console, 'CONFIG', self.spool.parent), patch.object(results, 'retire_health'), patch.object(sys, 'stderr'):
            wc_console.boot()
        self.assertIn('save-captures', asked.call_args[0][0])
        self.assertEqual([path.name for path in self.spool.iterdir()], [f'left-{RUN}-x'])
        shutil.rmtree(self.spool)
        self.assertEqual(capture.set_aside(), 0)


if __name__ == '__main__':
    unittest.main()

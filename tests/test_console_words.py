"""What the console gets from the sensor to name things for people: the file on the owner's computer, and the radio's driver."""
import pathlib
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_capabilities  # noqa: E402
import wc_results  # noqa: E402

AT = 1798464031


class DownloadName(unittest.TestCase):
    def test_a_capture_opens_on_the_owners_computer_and_no_two_have_one_name(self):
        for name, wanted in (('capture.pcap0', 'capture-20261228-132031Z.pcap'), ('capture.pcap2', 'capture-20261228-132031Z-part3.pcap'),
                             ('capture.pcap', 'capture-20261228-132031Z.pcap'), ('scan.pcap', 'scan-20261228-132031Z.pcap'),
                             ('traffic.pcap0', 'traffic.pcap'), ('traffic.pcap1', 'traffic-part2.pcap')):
            self.assertEqual(wc_results.download_name(name, AT), wanted)

    def test_every_other_file_keeps_its_name(self):
        for name in ('capture-1798464031000000000.pcap', 'Kismet-2026.kismet', 'report.pdf', 'traffic.pcapng', 'x.json'):
            self.assertEqual(wc_results.download_name(name, AT), name)

    def test_the_list_says_both_names_and_the_stored_one_stays(self):
        with tempfile.TemporaryDirectory() as folder:
            base = pathlib.Path(folder)
            run = base / 'tools/capture/runs/a'
            run.mkdir(parents=True)
            (run / 'capture.pcap0').write_bytes(b'test')
            import os
            os.utime(run / 'capture.pcap0', (AT, AT))
            with patch.object(wc_results, 'ROOT', base / 'console'), patch.object(wc_results, 'TOOLS', base / 'tools'), \
                    patch.object(wc_results, 'RUNTIME', base / 'run'):
                (base / 'run').mkdir()
                wc_results.index_files(force=True)
                file = wc_results.listing()['artifacts'][0]
                self.assertEqual((file['name'], file['download_name']), ('capture.pcap0', 'capture-20261228-132031Z.pcap'))
                import zipfile
                with zipfile.ZipFile(wc_results.bundle([], [file['id']])) as archive:
                    self.assertIn(f"artifacts/{file['id']}/capture-20261228-132031Z.pcap", archive.namelist())


class Driver(unittest.TestCase):
    def test_a_radio_says_its_driver_and_one_without_says_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            system = pathlib.Path(folder)
            (system / 'class/net').mkdir(parents=True)
            (system / 'bus/drivers/mt7925u').mkdir(parents=True)
            (system / 'devices/usb1').mkdir(parents=True)
            (system / 'devices/usb1/driver').symlink_to(system / 'bus/drivers/mt7925u')
            for phy in ('phy0', 'phy1'):
                (system / 'class/ieee80211' / phy).mkdir(parents=True)
            (system / 'class/ieee80211/phy0/device').symlink_to(system / 'devices/usb1')
            answer = types.SimpleNamespace(returncode=0, stdout='')
            radios = wc_capabilities.radio_inventory(system, run=lambda *a, **k: answer, management=set())
            self.assertEqual([r.get('driver') for r in radios], ['mt7925u', None])


if __name__ == '__main__':
    unittest.main()

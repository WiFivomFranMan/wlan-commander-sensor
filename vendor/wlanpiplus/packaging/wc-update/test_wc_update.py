#!/usr/bin/python3
"""Tests for wc-update, against a pretended sensor.

No sensor, no network beyond 127.0.0.1, no root. Every path of wc-update goes through Env.path(), and every
helper is named by a setting, so a temporary folder is a complete sensor.

Run:  bash vendor/wlanpiplus/packaging/wc-update/run-tests.sh
"""
import http.server
import importlib.util
import json
import re
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

# A test run can point this at a changed copy of wc-update.
SCRIPT = Path(os.environ.get(
    'WC_UPDATE_SCRIPT',
    Path(__file__).resolve().parents[2] / 'source-codes/kali-arm/bsp/scripts/wc-update'))


def load_module():
    spec = importlib.util.spec_from_loader(
        'wc_update', importlib.machinery.SourceFileLoader('wc_update', str(SCRIPT)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wc = load_module()


# --------------------------------------------------------------------------
# a fake sensor
# --------------------------------------------------------------------------

# A quoted heredoc, not `echo "$msg"`: a shell would take the quotes out of the JSON.
STUB = """#!/bin/sh
# recorded-argv stub for %(name)s
printf '%%s\\n' "$*" >> "%(log)s"
cat <<'WC_STUB_MESSAGE'
%(message)s
WC_STUB_MESSAGE
exit %(code)d
"""


class FakeSensor:
    """A temp directory that wc-update cannot tell from a WLAN Pi Go.

    Helpers are shell stubs that append their argv to <root>/calls/<name> and
    exit with whatever code the test asked for, so "did it call
    update-alternate-partition?" is answered by a file existing rather than by
    inspecting a mock.
    """

    def __init__(self, product='wlanpi-go', version='1.0.9'):
        self.dir = Path(tempfile.mkdtemp(prefix='wc-update-test-'))
        self.calls = self.dir / 'calls'
        self.calls.mkdir()
        (self.dir / 'bin').mkdir()
        (self.dir / 'etc/default').mkdir(parents=True)
        (self.dir / 'proc/net').mkdir(parents=True)
        (self.dir / 'sys/class/net').mkdir(parents=True)
        (self.dir / 'sys/class/power_supply').mkdir(parents=True)
        (self.dir / 'data/updates').mkdir(parents=True)
        (self.dir / 'run/wlan-commander').mkdir(parents=True)
        if product:
            (self.dir / 'etc/wlan-commander-release').write_text(
                'WC_PRODUCT=%s\nWC_IMAGE=wlan-commander-%s\nWC_VERSION=%s\n'
                'WC_BRANCH=go-app-compat\nWC_COMMIT=%s\nWC_BUILT=2026-09-01T00:00:00Z\n'
                % (product, product, version, 'a' * 40))
        # Empty tables, so the readers exercise the real parse rather than the
        # "file missing" branch unless a test asks for that.
        for name in ('proc/net/tcp', 'proc/net/tcp6'):
            (self.dir / name).write_text(
                '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt\n')
        # Root-relative on purpose: Env.path() prefixes every one of these with
        # --root, exactly as it does on a real sensor where root is /.
        self.settings = {
            'WC_UPDATE_DOWNLOAD_DIR': '/data/updates',
            'WC_UPDATE_STATE_DIR': '/data/wlan-commander/update',
            'WC_UPDATE_CORE_WAIT': '0',
            'WC_UPDATE_CORE_TIMEOUT': '1',
            'WC_UPDATE_RADIO_WAIT': '0',
            'WC_UPDATE_FREE_MARGIN_BYTES': '0',
        }
        for name in ('verify-artifact.sh', 'boot-info', 'update-alternate-partition',
                     'tryboot-alternate', 'commit-current-partition', 'wc-install-deb'):
            self.stub(name)
        self.stub('systemctl', message='')          # no failed units
        # An A/B unit by default, on an ext4 /data. Tests that care about the
        # two-partition units in the field say so explicitly.
        self.set_layout(range(1, 8))
        self.set_mounts([('/', 'ext4', '/dev/mmcblk0p5'),
                         ('/data', 'ext4', '/dev/mmcblk0p7')])

    # -- setup
    def stub(self, name, code=0, message='ok'):
        path = self.dir / 'bin' / name
        path.write_text(STUB % {'name': name, 'log': self.calls / name,
                                'message': message, 'code': code})
        path.chmod(0o755)
        key = {'verify-artifact.sh': 'WC_UPDATE_VERIFIER',
               'boot-info': 'WC_UPDATE_BOOT_INFO',
               'update-alternate-partition': 'WC_UPDATE_FLASH',
               'tryboot-alternate': 'WC_UPDATE_TRYBOOT',
               'commit-current-partition': 'WC_UPDATE_COMMIT',
               'wc-install-deb': 'WC_UPDATE_DEB_INSTALLER',
               'wc-userlayer': 'WC_UPDATE_USERLAYER',
               'systemd-run': 'WC_UPDATE_SYSTEMD_RUN',
               'systemctl': 'WC_UPDATE_SYSTEMCTL',
               'wc-tailscale': 'WC_UPDATE_TAILSCALE'}[name]
        self.settings[key] = str(path)
        return path

    def write_config(self):
        (self.dir / 'etc/default/wc-update').write_text(
            ''.join('%s=%s\n' % kv for kv in sorted(self.settings.items())))

    @property
    def download_dir(self):
        return self.dir / 'data/updates'

    @property
    def state_dir(self):
        return self.dir / 'data/wlan-commander/update'

    def env(self):
        self.write_config()
        # No environment on purpose: a WC_UPDATE_* of the person at the keyboard must not reach a test.
        return wc.Env(root=self.dir, environ={})

    def updater(self):
        return wc.Updater(self.env(), log=lambda message: None)

    # -- assertions
    def called(self, name):
        path = self.calls / name
        return path.read_text().splitlines() if path.exists() else []

    # -- fake hardware
    def add_radio(self, iface='wlan0', driver='iwlwifi', kind='1', phy=None):
        base = self.dir / 'sys/class/net' / iface
        base.mkdir(parents=True)
        if phy is None:
            (base / 'phy80211').mkdir()
        else:
            target = self.dir / 'sys/class/ieee80211' / phy
            target.mkdir(parents=True, exist_ok=True)
            os.symlink(target, base / 'phy80211')
        (base / 'type').write_text(kind + '\n')
        (base / 'operstate').write_text('up\n')
        (base / 'device').mkdir(parents=True, exist_ok=True)
        target = self.dir / 'sys/bus/pci/drivers' / driver
        target.mkdir(parents=True, exist_ok=True)
        os.symlink(target, base / 'device' / 'driver')

    def add_usb_radio(self, iface, driver='mt7925u', usb='0846:9072', port='2-1', phy='phy1'):
        """A plug-in adapter: on the USB bus, with its driver bound to interface 0."""
        self.add_radio(iface, driver, phy=phy)
        card = self.dir / 'sys/devices/usb' / port
        (card / (port + ':1.0')).mkdir(parents=True, exist_ok=True)
        for name, value in zip(('idVendor', 'idProduct'), usb.split(':')):
            (card / name).write_text(value + '\n')
        device = self.dir / 'sys/class/net' / iface / 'device'
        os.symlink(os.readlink(device / 'driver'), card / (port + ':1.0') / 'driver')
        (device / 'driver').unlink()
        device.rmdir()
        os.symlink(card / (port + ':1.0'), device)
        bus = self.dir / 'sys/bus/usb/devices'
        bus.mkdir(parents=True, exist_ok=True)
        os.symlink(card, bus / port)
        self.add_usb_hub()

    def add_usb_hub(self):
        hub = self.dir / 'sys/bus/usb/devices/usb2'
        if not hub.exists():
            hub.mkdir(parents=True)
            (hub / 'idVendor').write_text('1d6b\n')
            (hub / 'idProduct').write_text('0003\n')

    def lose_radio(self, iface, phy, unplug=None):
        """The interface goes; with `unplug`, the adapter leaves the USB bus too."""
        import shutil
        shutil.rmtree(self.dir / 'sys/class/net' / iface)
        shutil.rmtree(self.dir / 'sys/class/ieee80211' / phy, ignore_errors=True)
        if unplug:
            (self.dir / 'sys/bus/usb/devices' / unplug).unlink()

    def add_process(self, pid, comm, cmdline=None):
        base = self.dir / 'proc' / str(pid)
        base.mkdir(parents=True)
        (base / 'comm').write_text(comm + '\n')
        (base / 'cmdline').write_text('\x00'.join((cmdline or [comm])) + '\x00')

    def add_connection(self, remote_hex, port, state='01', family='tcp'):
        path = self.dir / 'proc/net' / family
        path.write_text(path.read_text() + '   0: 0100007F:%04X %s:C001 %s 00000000:00000000\n'
                        % (port, remote_hex, state))

    def set_layout(self, numbers, disk='mmcblk0'):
        base = self.dir / 'sys/class/block' / disk
        if base.exists():
            import shutil
            shutil.rmtree(base)
        base.mkdir(parents=True)
        for number in numbers:
            (base / ('%sp%d' % (disk, number))).mkdir()

    def set_mounts(self, entries):
        """entries: [(mountpoint, fstype, source)] -- written as /proc/self/mountinfo."""
        (self.dir / 'proc/self').mkdir(parents=True, exist_ok=True)
        lines = []
        for index, (mountpoint, fstype, source) in enumerate(entries):
            lines.append('%d 1 8:0 / %s rw,relatime shared:1 - %s %s rw'
                         % (30 + index, mountpoint, fstype, source))
        (self.dir / 'proc/self/mountinfo').write_text('\n'.join(lines) + '\n')

    def boot_info_stub(self, json_body='{}', inactive_release=None, release_exit=2):
        """A boot-info that answers both --json and --inactive-release.

        The second is how wc-update reads the flashed partition's own marker: it
        never mounts the spare itself, because update-alternate-partition and
        tryboot-alternate both refuse while it is mounted.
        """
        body = ('printf \'WC_PRODUCT=wlanpi-go\\nWC_VERSION={v}\\n\'\nexit 0\n'
                .format(v=inactive_release) if inactive_release
                else 'exit {c}\n'.format(c=release_exit))
        path = self.dir / 'bin' / 'boot-info'
        path.write_text(
            '#!/bin/sh\n'
            'printf \'%s\\n\' "$*" >> "{log}"\n'
            'if [ "$1" = "--inactive-release" ]; then\n{body}fi\n'
            "cat <<'J'\n{json}\nJ\n"
            .format(log=self.calls / 'boot-info', body=body, json=json_body))
        path.chmod(0o755)
        self.settings['WC_UPDATE_BOOT_INFO'] = str(path)

    def add_power(self, name='ac', kind='Mains', online=None, capacity=None, scope=None):
        base = self.dir / 'sys/class/power_supply' / name
        base.mkdir(parents=True)
        (base / 'type').write_text(kind + '\n')
        if online is not None:
            (base / 'online').write_text(str(online) + '\n')
        if capacity is not None:
            (base / 'capacity').write_text(str(capacity) + '\n')
        if scope is not None:
            (base / 'scope').write_text(scope + '\n')

    def stage_record(self, artifact, tier='image', version='1.0.10', flashed=True,
                     baseline=None):
        record = {'tier': tier, 'artifact': str(artifact), 'version': version,
                  'sha256': wc.sha256_file(artifact), 'flashed': flashed,
                  'baseline': baseline or {'radios': [], 'board_identified': False}}
        path = self.state_dir / 'staged.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        wc.atomic_json(path, record)
        return record


CATALOGUE = {
    'checked_at': '2026-09-16',
    'wlanpi-go': {
        'version': '1.0.10',
        'download_url': 'https://example.invalid/wlan-commander-go-1.0.10.img.xz',
        'sig_url': 'https://example.invalid/wlan-commander-go-1.0.10.img.xz.sig',
        'sha256': '0' * 64,
        'size_bytes': 12,
        'notes_url': 'https://example.invalid/notes',
    },
}


def catalogue_file(sensor, value=None):
    path = sensor.dir / 'catalogue.json'
    path.write_text(json.dumps(value if value is not None else CATALOGUE))
    return str(path)


# --------------------------------------------------------------------------
# a Range-capable HTTP server, so the resume test exercises the real code path
# --------------------------------------------------------------------------

class StubServer(socketserver.ThreadingTCPServer):
    """The base of every web server these tests start.

    A socket can be reported ready and then have nothing to accept. Without a time limit accept() would wait
    for ever.
    """

    def server_activate(self):
        super().server_activate()
        self.socket.settimeout(1)

    def serve(self):
        # shutdown() waits out one poll. At the default 0.5 s that was most of
        # the time the whole suite took.
        self.serve_forever(poll_interval=0.01)


class RangeServer(StubServer):
    allow_reuse_address = True
    daemon_threads = True
    body = b''
    honour_range = True
    served = None


class RangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *_args):
        pass

    def do_GET(self):
        getattr(self.server, 'seen_agents', []).append(
            self.headers.get('User-Agent'))
        body = self.server.body
        start = 0
        header = self.headers.get('Range')
        if header and self.server.honour_range and header.startswith('bytes='):
            start = int(header.split('=', 1)[1].split('-', 1)[0])
            self.send_response(206)
            self.send_header('Content-Range', 'bytes %d-%d/%d'
                             % (start, len(body) - 1, len(body)))
        else:
            self.send_response(200)
        chunk = body[start:]
        self.server.served = (start, len(chunk))
        self.send_header('Content-Length', str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)


class Serving:
    def __init__(self, body, honour_range=True):
        self.server = RangeServer(('127.0.0.1', 0), RangeHandler)
        self.server.body = body
        self.server.honour_range = honour_range
        self.server.seen_agents = []

    def __enter__(self):
        threading.Thread(target=self.server.serve, daemon=True).start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return 'http://127.0.0.1:%d/file.bin' % self.server.server_address[1]


class MinimalHTTP(StubServer):
    allow_reuse_address = True
    daemon_threads = True


def status_handler(status):
    """A handler answering one fixed status line, for the 5xx-is-not-health test."""

    class H(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.recv(1024)
                self.request.sendall(
                    ('HTTP/1.1 %s\r\nContent-Length: 0\r\n\r\n' % status).encode())
            except OSError:
                pass
    return H


class OkHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'ok')


class CoreStub:
    """Something on port 31415: wlanpi-core, or something that is not.

    speak_http=False answers with a text that is no HTTP. Silence would not do: the time limit would catch
    it, not the check of the answer.
    """

    def __init__(self, speak_http=True, banner=b'SSH-2.0-OpenSSH_9.6\r\n', status=None):
        self.speak_http = speak_http
        self.banner = banner
        if speak_http:
            handler = OkHandler if status is None else status_handler(status)
            self.server = MinimalHTTP(('127.0.0.1', 0), handler)
        else:
            self.raw = socket.socket()
            self.raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.raw.bind(('127.0.0.1', 0))
            self.raw.listen(4)
            # Closing a socket does not wake a thread already in accept() on Linux.
            self.raw.settimeout(0.05)
            self.stop = threading.Event()

    def _talk(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.raw.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                connection.sendall(self.banner)
            except OSError:
                pass
            finally:
                connection.close()

    def __enter__(self):
        target = self.server.serve if self.speak_http else self._talk
        threading.Thread(target=target, daemon=True).start()
        return self

    def __exit__(self, *_exc):
        if self.speak_http:
            self.server.shutdown()
            self.server.server_close()
        else:
            self.stop.set()
            self.raw.close()

    @property
    def port(self):
        return (self.server.server_address if self.speak_http else self.raw.getsockname())[1]


# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# What a test may hold fast: the field names of update.json, `state`, `reason_kind` and `progress.phase`.
# Programs depend on those. The sentences may change, so a test only asks what a sentence has to mention and
# which wrong word it must not use: `mentions` and `assert_never_says`.
# --------------------------------------------------------------------------

def mentions(text, *needles):
    """True when every needle appears, case-insensitively."""
    lowered = (text or '').lower()
    return all(needle.lower() in lowered for needle in needles)


class Base(unittest.TestCase):
    def assert_says(self, text, *needles):
        self.assertTrue(mentions(text, *needles),
                        'expected %s in: %r' % (list(needles), text))

    def assert_never_says(self, text, *forbidden):
        """A right refusal with a wrong explanation sends people the wrong way, so check that the wrong word is
        absent.
        """
        for word in forbidden:
            self.assertNotIn(word.lower(), (text or '').lower(),
                             'must not say %r: %r' % (word, text))

    # Only claims are forbidden: "the file is damaged" is one, "nothing says whether the file is damaged" is
    # not.
    _CLAIM = re.compile(r'\b(?:is|was|are|were|looks?|seems?|appears?)\s+'
                        r'(?:\w+\s+){0,2}(?:corrupt|corrupted|damaged)\b'
                        r'|\bcorrupted\b', re.I)
    _HEDGE = re.compile(r'\b(?:whether|cannot|can\'t|could not|unable|nothing to say|'
                        r'no way to|not known|unclear|or merely|rather than)\b', re.I)

    def assert_never_claims_damage(self, text):
        """Forbid ASSERTING damage, not mentioning the possibility of it."""
        text = text or ''
        for m in self._CLAIM.finditer(text):
            window = text[max(0, m.start() - 60):m.start()]
            if self._HEDGE.search(window):
                continue          # hedged: naming a possibility, not claiming it
            self.fail('must not CLAIM damage (matched %r): %r' % (m.group(0), text))

    def setUp(self):
        self.sensor = FakeSensor()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.sensor.dir, ignore_errors=True)

    def artifact(self, name='image.img.xz', body=b'hello world!', signature=True):
        path = self.sensor.download_dir / name
        path.write_bytes(body)
        if signature:
            path.with_name(path.name + '.sig').write_bytes(b'not a real signature')
        return path


# --------------------------------------------------------------------------

class VersionComparison(Base):
    """The same cases as in the phone apps."""

    def test_dotted_numbers_compare_numerically_not_lexically(self):
        self.assertEqual(wc.compare_versions('1.0.9', '1.0.10'), 'update_available')
        self.assertEqual(wc.compare_versions('1.0.10', '1.0.9'), 'newer')
        self.assertEqual(wc.compare_versions('1.0.9', '1.0.9'), 'up_to_date')
        # The bug a lexical compare produces, named so a regression is unmistakable.
        self.assertNotEqual(wc.compare_versions('1.0.9', '1.0.10'), 'newer')

    def test_differing_component_counts(self):
        self.assertEqual(wc.compare_versions('1.0', '1.0.0'), 'up_to_date')
        self.assertEqual(wc.compare_versions('1.1', '1.0.9'), 'newer')
        self.assertEqual(wc.compare_versions('1.0.0.1', '1.0.0'), 'newer')

    def test_leading_v_and_trailing_suffix(self):
        self.assertEqual(wc.numeric_parts('v25.10.2-kali'), [25, 10, 2])
        self.assertEqual(wc.compare_versions('v25.10.1-kali', 'v25.10.2-kali'),
                         'update_available')

    def test_malformed_versions_never_crash_and_never_compare_greater(self):
        for bad in ('', '   ', 'latest', 'v', '1.0.x', '..', '1.0-rc.3', None,
                    '2026.09.07+1876915', '9' * 20 + '.0'):
            self.assertIsNone(wc.numeric_parts(bad), repr(bad))
            state = wc.compare_versions(bad, '1.0.10')
            self.assertEqual(state, 'unknown', repr(bad))
            # The failure that matters: an unparseable version must never be
            # read as newer than a real one, which would suppress every update.
            self.assertNotEqual(state, 'newer', repr(bad))

    def test_known_versions_resolves_only_the_unorderable_case(self):
        known = ['2026.09.01+aaaaaaa', '2026.09.07+1876915']
        self.assertEqual(
            wc.compare_with_known('2026.09.01+aaaaaaa', '2026.09.07+1876915', known),
            'update_available')
        # A locally built board reports a version nobody published: still unknown.
        self.assertEqual(
            wc.compare_with_known('2026.09.05+local', '2026.09.07+1876915', known), 'unknown')
        # It can never override an ordering.
        self.assertEqual(wc.compare_with_known('1.0.10', '1.0.9', ['1.0.10']), 'newer')


class Catalogue(Base):
    def test_check_reports_an_available_update(self):
        result = wc.check(self.sensor.env(), source=catalogue_file(self.sensor))
        self.assertEqual(result['comparison'], 'update_available')
        self.assertEqual(result['latest'], '1.0.10')
        self.assertEqual(result['sha256'], '0' * 64)
        self.assertEqual(result['catalogue_checked_at'], '2026-09-16')

    def test_unlisted_product_is_unknown_not_up_to_date(self):
        result = wc.check(self.sensor.env(),
                          catalogue={'checked_at': 'x', 'nanopi-zero2': {'version': '9.9.9'}})
        self.assertEqual(result['comparison'], 'unknown')
        self.assertIn('catalogue lists no wlanpi-go', result['reason'])

    def test_channel_filters_entries(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['channel'] = 'beta'
        result = wc.check(self.sensor.env(), catalogue=value)
        self.assertEqual(result['comparison'], 'unknown')
        self.sensor.settings['WC_UPDATE_CHANNEL'] = 'beta'
        self.assertEqual(wc.check(self.sensor.env(), catalogue=value)['comparison'],
                         'update_available')

    def test_minimum_supported_version_refuses_rather_than_offering(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['minimum_supported_version'] = '1.0.10'
        result = wc.check(self.sensor.env(), catalogue=value)
        self.assertEqual(result['comparison'], 'unsupported')
        # A new signing key: the message has to lead to the version in between, not to another try or a
        # reflash. It names both versions and does not blame the download.
        self.assert_says(result['reason'], '1.0.10', '1.0.9')
        self.assert_never_says(result['reason'], 'corrupt', 'reflash', 'retry')

    def test_minimum_supported_version_names_the_release_to_install_first(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['minimum_supported_version'] = '1.0.10'
        document = self.sensor.updater().cmd_check(
            source=catalogue_file(self.sensor, value))
        # Not reflash_required: the catalogue does not say whether a new key or a new layout is the reason.
        self.assertEqual(document['state'], 'prerequisite_required')
        self.assertEqual(document['reason_kind'], 'unsupported_version')
        self.assertNotEqual(document['state'], 'idle')
        self.assertNotEqual(document['state'], 'reflash_required')
        self.assert_says(document['reason'], '1.0.10')
        self.assert_never_says(document['reason'], 'corrupt', 'reflash')

    def test_oversized_catalogue_is_rejected(self):
        path = self.sensor.dir / 'big.json'
        path.write_text('{"pad":"' + 'x' * (wc.MAX_CATALOGUE_BYTES + 10) + '"}')
        with self.assertRaises(wc.Failure):
            wc.fetch_catalogue(self.sensor.env(), str(path))

    def bridged_sensor(self, version):
        """A sensor whose route module can't measure the running system, as under ProtectSystem=full: findmnt
        then lists /boot/firmware twice.
        """
        sensor = FakeSensor(product='wlan-commander-sensor', version=version)
        lib = sensor.dir / 'usr/local/lib/wc-unified'
        lib.mkdir(parents=True)
        (lib / 'wc_update_route.py').write_text(
            'def runtime_context():\n'
            '    raise ValueError("mixed root and boot slots")\n'
            'def select_catalogue(catalogue, context):\n'
            '    raise AssertionError("never reached without a context")\n')
        self.addCleanup(sys.modules.pop, 'wc_update_route', None)
        self.addCleanup(lambda: sys.path.remove(str(lib)) if str(lib) in sys.path else None)
        catalogue = {'checked_at': '2026-11-17', 'wlan-commander-sensor': {
            'version': '2.1.44', 'channel': 'beta', 'minimum_supported_version': '2.1.38',
            'download_url': 'https://example.invalid/wlan-commander-sensor-2.1.44-ota.img.xz',
            'sha256': '0' * 64,
            'kernel_bridge': {'schema': 1, 'source_versions': ['2.1.36', '2.1.37']}}}
        sensor.settings['WC_UPDATE_CHANNEL'] = 'beta'
        return sensor, catalogue

    def test_a_bridge_for_other_versions_never_measures_this_unit(self):
        # A sensor the bridge is not for gets its catalogue unchanged, so a measurement that can't be taken
        # must not stop its ordinary check.
        sensor, catalogue = self.bridged_sensor('2.1.43')
        result = wc.check(sensor.env(), catalogue=catalogue)
        self.assertEqual(result['comparison'], 'update_available')
        self.assertEqual(result['latest'], '2.1.44')

    def test_a_bridge_source_unit_still_refuses_without_a_measurement(self):
        # The protection stays where it matters: a unit the bridge is for must not
        # take the ordinary offer when its runtime cannot be measured.
        sensor, catalogue = self.bridged_sensor('2.1.37')
        with self.assertRaises(wc.Failure) as caught:
            wc.check(sensor.env(), catalogue=catalogue)
        self.assertEqual(caught.exception.kind, 'prerequisite_unverifiable')
        self.assert_says(str(caught.exception), 'mixed root and boot slots')

    def test_missing_release_marker_is_unknown_not_up_to_date(self):
        (self.sensor.dir / 'etc/wlan-commander-release').unlink()
        result = wc.check(self.sensor.env(), catalogue=CATALOGUE)
        self.assertEqual(result['comparison'], 'unknown')
        self.assertIn('no WC_PRODUCT', result['reason'])


class Downloading(Base):
    def test_resumes_from_a_partial_file_instead_of_restarting(self):
        body = bytes(range(256)) * 40
        destination = self.sensor.download_dir / 'file.bin'
        destination.with_name('file.bin.part').write_bytes(body[:4000])
        with Serving(body) as server:
            wc.Download(self.sensor.env(), server.url, destination,
                        expected_size=len(body)).run()
            served_from, served_len = server.server.served
        self.assertEqual(destination.read_bytes(), body)
        # Continued, not started again: the server was asked for the rest only.
        self.assertEqual(served_from, 4000)
        self.assertEqual(served_len, len(body) - 4000)
        self.assertFalse(destination.with_name('file.bin.part').exists())

    def test_a_server_ignoring_range_restarts_rather_than_appending(self):
        body = b'ABCDEFGHIJ' * 100
        destination = self.sensor.download_dir / 'file.bin'
        destination.with_name('file.bin.part').write_bytes(b'garbage')
        with Serving(body, honour_range=False) as server:
            wc.Download(self.sensor.env(), server.url, destination,
                        expected_size=len(body)).run()
        # Appending would give len(body) + 7 bytes of nonsense that still hashes
        # to something, which is exactly the corruption resume exists to avoid.
        self.assertEqual(destination.read_bytes(), body)

    def test_a_short_download_is_a_failure_not_a_truncated_file(self):
        body = b'x' * 50
        destination = self.sensor.download_dir / 'file.bin'
        with Serving(body) as server:
            with self.assertRaises(wc.Failure):
                wc.Download(self.sensor.env(), server.url, destination,
                            expected_size=999).run()
        self.assertFalse(destination.exists())

    def test_insufficient_free_space_refuses_before_writing(self):
        self.sensor.settings['WC_UPDATE_FREE_MARGIN_BYTES'] = str(1 << 62)
        destination = self.sensor.download_dir / 'file.bin'
        with Serving(b'x' * 10) as server:
            with self.assertRaises(wc.Failure) as caught:
                wc.Download(self.sensor.env(), server.url, destination,
                            expected_size=10).run()
        self.assertIn('not enough space', str(caught.exception))


class Verification(Base):
    def test_sha256_mismatch_stops_and_never_calls_the_flasher(self):
        artifact = self.artifact()
        updater = self.sensor.updater()
        document = updater.cmd_stage(artifact=artifact, sha256='f' * 64, version='1.0.10')
        self.assertEqual(document['state'], 'failed')
        self.assertIn('sha256 mismatch', document['reason'])
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        # And nothing was recorded as staged, so `install` has nothing to install.
        self.assertIsNone(updater.staged())

    def test_a_failed_signature_stops_and_never_calls_the_flasher(self):
        artifact = self.artifact()
        self.sensor.stub('verify-artifact.sh', code=1, message='pinned key did not verify')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['state'], 'failed')
        self.assertIn('pinned key did not verify', document['reason'])
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_the_hash_is_checked_before_the_signature(self):
        """A wrong hash must not even reach the verifier."""
        artifact = self.artifact()
        self.sensor.updater().cmd_stage(artifact=artifact, sha256='f' * 64, version='1.0.10')
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])

    def test_a_missing_sha256_is_a_refusal_not_a_skipped_check(self):
        artifact = self.artifact()
        with self.assertRaises(wc.Failure) as caught:
            wc.verify(self.sensor.env(), artifact, None)
        self.assertIn('refusing to verify by absence', str(caught.exception))

    def test_a_missing_signature_file_is_a_refusal(self):
        artifact = self.artifact(signature=False)
        with self.assertRaises(wc.Failure) as caught:
            wc.verify(self.sensor.env(), artifact, wc.sha256_file(artifact))
        self.assertIn('no signature beside the artifact', str(caught.exception))
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])

    def test_a_good_artifact_is_flashed_and_recorded(self):
        artifact = self.artifact()
        self.sensor.add_radio('wlan0', 'iwlwifi', phy='phy0')
        self.sensor.add_radio('mon0', 'iwlwifi', phy='phy0')
        updater = self.sensor.updater()
        document = updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                     version='1.0.10')
        self.assertEqual(document['state'], 'ready')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [str(artifact)])
        staged = updater.staged()
        self.assertEqual(staged['version'], '1.0.10')
        self.assertTrue(staged['flashed'])
        # The baseline is captured while the device is known good, because after
        # the reboot there is nothing left to compare against.
        self.assertEqual(staged['baseline']['radios'], ['iwlwifi'])
        self.assertEqual(staged['baseline']['radio_fingerprint_kind'], 'physical-wiphy-v1')
        # No wc-tailscale on this image: nothing to compare after the update.
        self.assertIsNone(staged['baseline']['tailscale'])

    def test_a_relative_push_is_recorded_as_an_absolute_path(self):
        # install and the next slot's hand-back read the record from other working
        # directories; a relative path rolled back a real trial.
        artifact = self.artifact()
        cwd = os.getcwd()
        os.chdir(artifact.parent)
        try:
            self.sensor.updater().cmd_stage(artifact=Path(artifact.name), sha256=wc.sha256_file(artifact),
                                            signature=Path(artifact.name + '.sig'), version='1.0.10')
        finally:
            os.chdir(cwd)
        record = json.loads((self.sensor.state_dir / 'staged.json').read_text())
        for key, path in (('artifact', artifact), ('signature', artifact.with_name(artifact.name + '.sig'))):
            self.assertTrue(os.path.isabs(record[key]), record[key])
            self.assertEqual(Path(record[key]).resolve(), path.resolve())

    def test_stage_records_the_tailscale_enrollment(self):
        artifact = self.artifact()
        self.sensor.stub('wc-tailscale', message='{"schema": 1, "enrolled": true, '
                                                 '"control_url": "https://headscale.example.net", "state": "connected"}')
        updater = self.sensor.updater()
        updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(updater.staged()['baseline']['tailscale'],
                         {'enrolled': True, 'control_url': 'https://headscale.example.net', 'state': 'connected'})
        self.assertEqual(self.sensor.called('wc-tailscale'), ['baseline'])


class RadiosUnpluggedBeforeTheRestart(Base):
    """An adapter that was unplugged between staging and installing is not the new version's fault. It is
    decided before the restart, on the version that is known to work; after it, every expected radio must be
    there.
    """

    def setUp(self):
        super().setUp()
        self.sensor.add_usb_hub()
        self.sensor.add_radio('wlan0', 'brcmfmac', phy='phy0')

    def stage(self):
        path = self.sensor.download_dir / 'wlan-commander-go-1.0.10.img.xz'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'artifact')
        path.with_name(path.name + '.sig').write_bytes(b'signature')
        document = self.sensor.updater().cmd_stage(artifact=path, sha256=wc.sha256_file(path),
                                                   version='1.0.10')
        self.assertEqual(document['state'], 'ready', document.get('reason'))

    def install(self):
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'installing', document.get('reason'))
        self.assertEqual(len(self.sensor.called('tryboot-alternate')), 1)
        return json.loads((self.sensor.state_dir / 'pending-tryboot.json').read_text())['baseline']

    def confirm(self):
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A"}')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            return self.sensor.updater().cmd_confirm()

    def refused(self, document):
        self.assertEqual(document['state'], 'failed')
        self.assertIn('radios present', document['reason'])
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_an_adapter_unplugged_before_the_restart_does_not_fail_the_update(self):
        self.sensor.add_usb_radio('wlan1')
        self.stage()
        self.assertEqual(self.sensor.updater().staged()['baseline']['radios'], ['brcmfmac', 'mt7925u'])
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        self.assertEqual(self.install()['radios'], ['brcmfmac'])
        self.assertEqual(self.confirm()['state'], 'committed')
        self.assertEqual(len(self.sensor.called('commit-current-partition')), 1)

    def test_an_adapter_that_is_plugged_in_but_dead_is_still_expected(self):
        self.sensor.add_usb_radio('wlan1')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])
        self.refused(self.confirm())

    def test_a_built_in_radio_that_went_missing_is_still_expected(self):
        self.sensor.add_radio('wlan1', 'iwlwifi', phy='phy1')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'iwlwifi'])
        self.refused(self.confirm())

    def test_a_built_in_radio_wired_as_usb_is_still_expected(self):
        # Cubie: the built-in radio is wired as USB, on an internal port.
        self.sensor.add_usb_radio('wlan1', driver='aic8800_fdrv', usb='a69c:8d81', port='3-1')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='3-1')
        self.assertEqual(self.install()['radios'], ['aic8800_fdrv', 'brcmfmac'])
        self.refused(self.confirm())

    def test_unplugging_one_of_two_identical_adapters_drops_exactly_one(self):
        self.sensor.add_usb_radio('wlan1', port='2-1', phy='phy1')
        self.sensor.add_usb_radio('wlan2', port='2-2', phy='phy2')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])
        self.sensor.lose_radio('wlan2', 'phy2')
        self.refused(self.confirm())

    def test_one_unplugged_and_one_dead_twin_still_expects_the_dead_one(self):
        self.sensor.add_usb_radio('wlan1', port='2-1', phy='phy1')
        self.sensor.add_usb_radio('wlan2', port='2-2', phy='phy2')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        self.sensor.lose_radio('wlan2', 'phy2')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])

    def test_an_adapter_moved_to_another_port_is_still_expected_once(self):
        self.sensor.add_usb_radio('wlan1', port='2-1', phy='phy1')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        self.sensor.add_usb_radio('wlan2', port='2-2', phy='phy2')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])

    def test_an_adapter_plugged_in_after_staging_must_work_on_the_new_image(self):
        self.stage()
        self.sensor.add_usb_radio('wlan1')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])
        self.sensor.lose_radio('wlan1', 'phy1')
        self.refused(self.confirm())

    def test_an_adapter_that_disappears_across_the_restart_still_refuses_and_says_what_to_do(self):
        # An image with broken USB looks exactly like this, so it is never excused.
        self.sensor.add_usb_radio('wlan1')
        self.stage()
        self.install()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        document = self.confirm()
        self.refused(document)
        self.assertIn('mt7925u', document['reason'])
        self.assertIn('If you unplugged it, prepare the update again', document['reason'])

    def test_an_unreadable_usb_bus_excuses_nothing(self):
        import shutil
        self.sensor.add_usb_radio('wlan1')
        self.stage()
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        shutil.rmtree(self.sensor.dir / 'sys/bus/usb')
        self.assertEqual(self.install()['radios'], ['brcmfmac', 'mt7925u'])

    def test_a_record_from_an_older_updater_is_left_exactly_as_it_was(self):
        self.sensor.add_usb_radio('wlan1')
        self.stage()
        path = self.sensor.state_dir / 'staged.json'
        record = json.loads(path.read_text())
        record['baseline'].pop('radio_usb', None)
        wc.atomic_json(path, record)
        self.sensor.lose_radio('wlan1', 'phy1', unplug='2-1')
        self.assertEqual(self.install(), record['baseline'])


class SafetyChecks(Base):
    def staged(self):
        artifact = self.artifact()
        return self.sensor.stage_record(artifact)

    def test_install_refuses_while_a_capture_is_running(self):
        self.staged()
        self.sensor.add_process(4242, 'tcpdump', ['tcpdump', '-i', 'wlan1mon', '-w', 'a.pcap'])
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'ready')
        self.assertIn('tcpdump (pid 4242)', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_install_refuses_while_a_monitor_interface_is_up(self):
        self.staged()
        self.sensor.add_radio('wlan1mon', 'iwlwifi', kind='803')
        document = self.sensor.updater().cmd_install()
        self.assertIn('monitor interface wlan1mon is up', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_a_managed_interface_is_not_mistaken_for_a_capture(self):
        self.staged()
        self.sensor.add_radio('wlan0', 'iwlwifi', kind='1')
        self.assertEqual(wc.running_capture(self.sensor.env()), [])

    def test_install_refuses_while_an_iw_scan_is_running(self):
        self.staged()
        self.sensor.add_process(77, 'iw', ['/usr/sbin/iw', 'dev', 'wlan0', 'scan'])
        document = self.sensor.updater().cmd_install()
        self.assertIn('iw scan (pid 77)', document['reason'])

    def test_install_refuses_while_a_phone_session_is_attached(self):
        self.staged()
        self.sensor.add_connection('0A501201', 31415)
        document = self.sensor.updater().cmd_install()
        self.assertIn('no app session attached', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_the_restage_finishes_the_install_the_owner_started(self):
        # The hand-back's second restart: the app reconnecting in between is expected.
        self.staged()
        self.sensor.add_connection('0A501201', 31415)
        self.sensor.settings['WC_UPDATE_RESUMED_INSTALL'] = '1'
        self.sensor.updater().cmd_install()
        self.assertEqual(len(self.sensor.called('tryboot-alternate')), 1)

    def test_a_loopback_connection_is_not_a_phone(self):
        self.staged()
        self.sensor.add_connection('0100007F', 31415)
        self.assertEqual(wc.app_sessions(self.sensor.env()), [])

    def test_ssh_is_not_counted_as_a_session(self):
        """Counting 22 would make a remote install impossible; see app_sessions()."""
        self.staged()
        self.sensor.add_connection('0A501201', 22)
        self.assertEqual(wc.app_sessions(self.sensor.env()), [])

    def test_install_refuses_on_a_flat_battery(self):
        self.staged()
        self.sensor.add_power('battery', 'Battery', capacity=11)
        document = self.sensor.updater().cmd_install()
        self.assertIn('on battery below 40%', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_external_power_satisfies_the_power_check(self):
        self.sensor.add_power('usb', 'USB', online=1)
        self.sensor.add_power('battery', 'Battery', capacity=11)
        ok, detail = wc.power_state(self.sensor.env())
        self.assertTrue(ok, detail)

    def test_pro_gpio_external_power_and_fail_closed(self):
        self.sensor.add_power('battery', 'Battery', capacity=0)
        env = self.sensor.env()
        for name, value in [('proc/device-tree/wc,carrier', 'wlanpi-pro\0'),
                            ('sys/class/gpio/chip0/label', 'pinctrl-bcm2711\n')]:
            path = env.path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
        for code, values, expected in [(0, '0 1', True), (0, '1 0', True),
                                       (0, '1 1', False), (0, 'garbage', False),
                                       (1, '0 1', False), (124, '', False)]:
            with self.subTest(code=code, values=values):
                with mock.patch.object(env, 'run', return_value=(code, values, '')) as run:
                    ok, detail = wc.power_state(env)
                    self.assertEqual(ok, expected, detail)
                    run.assert_called_once_with(
                        ['/usr/bin/gpioget', '--numeric', '--bias=pull-up',
                         '--chip', 'gpiochip0', '9', '7'], timeout=5)
        for path, value in [('proc/device-tree/wc,carrier', 'wlanpi-go\0'),
                            ('sys/class/gpio/chip0/label', 'pinctrl-bcm2712\n')]:
            env.path('proc/device-tree/wc,carrier').write_text('wlanpi-pro\0')
            env.path(path).write_text(value)
            with mock.patch.object(env, 'run') as run:
                self.assertFalse(wc.power_state(env)[0])
                run.assert_not_called()

    def test_power_profile_decides_on_a_board_that_publishes_one(self):
        # Cubie A7Z: its USB-C 3 tcpm supply is never online, and the power port
        # reports nothing. wc-power-profile's verdict is the answer.
        self.sensor.add_power('tcpm-source-psy-1-004e', 'USB', online=0)
        env = self.sensor.env()
        path = env.path('run/wc-power/profile.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        for profile, expected in [('full', True), ('phone', False)]:
            with self.subTest(profile=profile):
                path.write_text(json.dumps({'profile': profile, 'reason': 'test source'}))
                ok, detail = wc.power_state(env)
                self.assertEqual(ok, expected, detail)
                self.assertIn('test source', detail)
        # Full speed chosen in the app on the phone that powers the board: still a phone.
        for allowed, expected in [(False, False), (True, True)]:
            with self.subTest(updates_allowed=allowed):
                path.write_text(json.dumps({'profile': 'full', 'reason': 'test source', 'updates_allowed': allowed}))
                self.assertEqual(wc.power_state(env)[0], expected)
        # A Pi 4 limited on a phone says it still takes updates; the others say they do not.
        for allowed in (False, True):
            with self.subTest(phone_updates_allowed=allowed):
                path.write_text(json.dumps({'profile': 'phone', 'reason': 'test source', 'updates_allowed': allowed}))
                self.assertEqual(wc.power_state(env)[0], allowed)
        # A trial that crashed on an A7Z: the next start does not trust its charger, and one more
        # start is all it takes. "On a USB host's power" sent the owner looking for a phone.
        for before in ('', 'a host is on USB-C 3, but '):
            path.write_text(json.dumps({'profile': 'phone', 'source': 'unknown', 'updates_allowed': False,
                                        'reason': before + 'the previous boot lost power after lifting the cap'}))
            ok, detail = wc.power_state(env)
            self.assertFalse(ok)
            self.assertIn('restart the sensor once', detail)
            self.assertNotIn('USB host', detail)
        # Unreadable or unknown: fall through to the power_supply class, which
        # here has only the offline tcpm supply.
        for text in ('not json', json.dumps({'profile': 'other'})):
            with self.subTest(text=text):
                path.write_text(text)
                self.assertFalse(wc.power_state(env)[0])

    def test_a_supply_for_attached_devices_says_nothing_about_the_board(self):
        # Dragon Q8B: both USB-C ports are supplies that feed what is plugged in. The
        # kernel says so with scope=Device; with nothing attached they are offline.
        for port in ('01', '02'):
            self.sensor.add_power('ucsi-source-psy-pmic_glink.ucsi.' + port, 'USB', online=0, scope='Device')
        self.assertEqual(wc.power_state(self.sensor.env()), (True, 'no power supply reported'))
        # A mouse's battery is not the board's, neither empty nor full.
        self.sensor.add_power('hidpp_battery_0', 'Battery', capacity=5, scope='Device')
        self.assertTrue(wc.power_state(self.sensor.env())[0])
        self.sensor.add_power('battery', 'Battery', capacity=11, scope='System')
        self.sensor.add_power('hidpp_battery_1', 'Battery', capacity=90, online=1, scope='Device')
        self.assertFalse(wc.power_state(self.sensor.env())[0])

    def test_a_mains_board_with_no_power_supply_class_still_updates(self):
        ok, _ = wc.power_state(self.sensor.env())
        self.assertTrue(ok)
        self.sensor.settings['WC_UPDATE_REQUIRE_POWER'] = 'on'
        ok, detail = wc.power_state(self.sensor.env())
        self.assertFalse(ok)
        self.assertIn('WC_UPDATE_REQUIRE_POWER', detail)

    def test_install_refuses_when_the_staged_sha256_no_longer_matches(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact)
        artifact.write_bytes(b'something else entirely')
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'ready')
        self.assertIn('staged sha256 unchanged', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_install_refuses_when_the_staged_artifact_has_been_deleted(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact)
        artifact.unlink()
        document = self.sensor.updater().cmd_install()
        self.assertIn('staged artifact present', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_every_check_is_reported_not_just_the_first_failure(self):
        self.staged()
        self.sensor.add_process(4242, 'tcpdump')
        self.sensor.add_power('battery', 'Battery', capacity=3)
        document = self.sensor.updater().cmd_install()
        names = [c['name'] for c in document['checks']]
        self.assertIn('no capture or scan running', names)
        self.assertIn('power', names)
        self.assertIn('staged sha256 unchanged', names)
        self.assertIn('tcpdump', document['reason'])
        self.assertIn('battery', document['reason'])

    def test_a_clean_sensor_reaches_tryboot(self):
        self.staged()
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'installing')
        self.assertEqual(len(self.sensor.called('tryboot-alternate')), 1)

    def test_dry_run_checks_but_never_reboots(self):
        self.staged()
        document = self.sensor.updater().cmd_install(dry_run=True)
        self.assertEqual(document['state'], 'ready')
        self.assertEqual(self.sensor.called('tryboot-alternate'), ['--check'])

    def test_install_will_not_tryboot_a_record_that_was_never_flashed(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact, flashed=False)
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])


class PackageTier(Base):
    def test_a_deb_is_installed_through_install_deb_not_dpkg(self):
        artifact = self.artifact('wlan-commander-sensor_1.0.1_all.deb')
        updater = self.sensor.updater()
        staged = updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                   version='1.0.1')
        self.assertEqual(staged['tier'], 'package')
        # A package is not flashed anywhere.
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        document = updater.cmd_install()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual(self.sensor.called('wc-install-deb'), [str(artifact)])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_a_failed_package_install_is_reported_not_swallowed(self):
        artifact = self.artifact('wlan-commander-sensor_1.0.1_all.deb')
        self.sensor.stub('wc-install-deb', code=1,
                         message="ERROR: wlan-commander-sensor is 'iU' after install")
        updater = self.sensor.updater()
        updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.1')
        document = updater.cmd_install()
        self.assertEqual(document['state'], 'failed')
        self.assertIn("is 'iU' after install", document['reason'])

    def test_an_unverified_deb_is_never_handed_to_the_installer(self):
        artifact = self.artifact('wlan-commander-sensor_1.0.1_all.deb')
        self.sensor.stub('verify-artifact.sh', code=1, message='no signature chain')
        updater = self.sensor.updater()
        updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.1')
        updater.cmd_install()
        self.assertEqual(self.sensor.called('wc-install-deb'), [])


class BootState(Base):
    def test_json_mode_is_preferred(self):
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A"}')
        info = wc.boot_info(self.sensor.env())
        self.assertEqual((info['active'], info['default'], info['source']), ('B', 'A', 'json'))
        self.assertTrue(info['trybooted'])

    def test_explicit_firmware_flag_overrides_slot_difference(self):
        for active, default, flag in [('B', 'A', False), ('A', 'A', True)]:
            self.sensor.stub('boot-info', message=json.dumps(dict(active_set=active, default_set=default, is_tryboot=flag)))
            self.assertIs(wc.boot_info(self.sensor.env())['trybooted'], flag)

    def test_malformed_explicit_firmware_flag_is_unknown(self):
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A","is_tryboot":"false"}')
        self.assertIsNone(wc.boot_info(self.sensor.env())['trybooted'])

    def test_falls_back_to_the_human_summary(self):
        script = self.sensor.dir / 'bin' / 'boot-info'
        script.write_text(
            '#!/bin/sh\n'
            'printf \'%s\\n\' "$*" >> "{log}"\n'
            'if [ "$1" = "--json" ]; then exit 2; fi\n'
            'echo " - Currently on partition set: B"\n'
            'echo " - Default boot set in current autoboot.txt: A"\n'
            .format(log=self.sensor.calls / 'boot-info'))
        script.chmod(0o755)
        info = wc.boot_info(self.sensor.env())
        self.assertEqual((info['active'], info['default'], info['source']), ('B', 'A', 'text'))
        self.assertTrue(info['trybooted'])

    def test_a_missing_helper_is_unknown_never_a_guessed_false(self):
        self.sensor.settings['WC_UPDATE_BOOT_INFO'] = str(self.sensor.dir / 'bin/absent')
        info = wc.boot_info(self.sensor.env())
        self.assertIsNone(info['trybooted'])

    def test_the_default_without_autoboot_txt_parses_as_A(self):
        self.sensor.stub('boot-info',
                         message='{"active_set":"A","default_set":"A (default without autoboot.txt)"}')
        info = wc.boot_info(self.sensor.env())
        self.assertEqual(info['default'], 'A')
        self.assertFalse(info['trybooted'])


class Confirm(Base):
    def test_monitor_interfaces_count_each_physical_radio_once(self):
        self.sensor.add_radio('wlan1', 'mt7925u', phy='phy1')
        self.sensor.add_radio('mon0', 'mt7925u', phy='phy1')
        self.sensor.add_radio('wlan2', 'mt7921u', phy='phy2')
        self.assertEqual(wc.radio_fingerprint(self.sensor.env()), ['mt7921u', 'mt7925u'])

    def test_monitor_moving_to_another_radio_does_not_block_confirm(self):
        self.trybooted()
        self.pending(radios=('mt7921u', 'mt7925u'))
        path = self.sensor.state_dir / 'pending-tryboot.json'
        record = json.loads(path.read_text())
        record['baseline']['radio_fingerprint_kind'] = 'physical-wiphy-v1'
        wc.atomic_json(path, record)
        self.sensor.add_radio('wlan1', 'mt7925u', phy='phy7')
        self.sensor.add_radio('wlan2', 'mt7921u', phy='phy3')
        self.sensor.add_radio('mon0', 'mt7921u', phy='phy3')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')

    def test_monitor_cannot_hide_loss_of_second_same_driver_card(self):
        self.trybooted()
        self.pending(radios=('iwlwifi', 'iwlwifi'))
        path = self.sensor.state_dir / 'pending-tryboot.json'
        record = json.loads(path.read_text())
        record['baseline']['radio_fingerprint_kind'] = 'physical-wiphy-v1'
        wc.atomic_json(path, record)
        self.sensor.add_radio('wlan0', 'iwlwifi', phy='phy0')
        self.sensor.add_radio('mon0', 'iwlwifi', phy='phy0')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_two_same_driver_physical_cards_remain_distinct(self):
        self.sensor.add_radio('wlan0', 'iwlwifi', phy='phy9')
        self.sensor.add_radio('wlan1', 'iwlwifi', phy='phy4')
        self.sensor.add_radio('mon0', 'iwlwifi', phy='phy9')
        self.assertEqual(wc.radio_fingerprint(self.sensor.env()), ['iwlwifi', 'iwlwifi'])

    def test_legacy_interface_baseline_remains_strict(self):
        self.trybooted()
        self.pending(radios=('mt7921u', 'mt7925u', 'mt7925u'))
        self.sensor.add_radio('wlan1', 'mt7925u', phy='phy1')
        self.sensor.add_radio('wlan2', 'mt7921u', phy='phy2')
        self.sensor.add_radio('mon0', 'mt7921u', phy='phy2')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_legacy_monitor_cannot_hide_loss_of_same_driver_card(self):
        self.trybooted()
        self.pending(radios=('iwlwifi', 'iwlwifi'))
        self.sensor.add_radio('wlan0', 'iwlwifi', phy='phy0')
        self.sensor.add_radio('mon0', 'iwlwifi', phy='phy0')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_unknown_radio_baseline_format_cannot_commit(self):
        self.trybooted()
        self.pending(radios=())
        path = self.sensor.state_dir / 'pending-tryboot.json'
        record = json.loads(path.read_text())
        record['baseline']['radio_fingerprint_kind'] = 'unsupported-future-format'
        wc.atomic_json(path, record)
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def pending(self, radios=('iwlwifi',), board=False, failed_units=None):
        record = {'tier': 'image', 'artifact': 'x', 'version': '1.0.10', 'pending': True,
                  'baseline': {'radios': list(radios), 'board_identified': board}}
        if failed_units is not None:
            record['baseline']['failed_units'] = failed_units
        path = self.sensor.state_dir / 'pending-tryboot.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        wc.atomic_json(path, record)

    def trybooted(self):
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A"}')

    def test_committed_trial_is_not_committed_twice(self):
        self.sensor.stub('boot-info', message='{"active_set":"A","default_set":"A","is_tryboot":true}')
        document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'idle')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_healthy_commits(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual(len(self.sensor.called('commit-current-partition')), 1)

    def test_carried_user_layer_is_part_of_the_commit_decision(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t2 carried\n'
                                                 'user services as before\tok\t1 units match')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertIn('user layer: user packages present', [c['name'] for c in document['checks']])
        self.assertEqual(self.sensor.called('wc-userlayer'), ['verify', 'finish'])

    def test_a_restored_panel_asks_for_one_idle_restart_after_the_commit(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.stub('systemd-run')
        marker = self.sensor.dir / 'run/wlan-commander/display-restored'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{}')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual(len(self.sensor.called('systemd-run')), 1)
        self.assertIn('wc-display-restart', self.sensor.called('systemd-run')[0])
        self.assertTrue(self.sensor.called('systemd-run')[0].endswith('reboot-when-idle'))

    def test_a_restored_panel_does_not_fail_the_console_check_on_its_trial(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.stub('systemd-run')
        for path, text in (('usr/local/lib/wc-unified/wc_display.py', ''), ('data/settings/display.json', '{"enabled": true, "orientation": 0}'),
                           ('run/wc-board/board', 'raspberry-pi-5\n'), ('run/wlan-commander/display-restored', '{}')):
            target = self.sensor.dir / path; target.parent.mkdir(parents=True, exist_ok=True); target.write_text(text)
        self.sensor.settings['WC_UPDATE_PANEL_HEALTH_WAIT'] = '0'
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertIn('restored', [c['detail'] for c in document['checks'] if c['name'] == 'local touch console ready'][0])

    def test_no_restart_without_a_restored_panel(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.stub('systemd-run')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            self.assertEqual(self.sensor.updater().cmd_confirm()['state'], 'committed')
        self.assertEqual(self.sensor.called('systemd-run'), [])

    def confirm_with_failed(self, now, before=None):
        self.trybooted()
        self.pending(failed_units=before)
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.stub('systemctl', message=''.join(u + ' loaded failed failed X\n' for u in now))
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            return self.sensor.updater().cmd_confirm()

    def test_a_unit_that_newly_fails_blocks_the_commit_and_rolls_back(self):
        # A service that failed at every start before the update, too.
        document = self.confirm_with_failed(['wc-console-boot.service'], before=[])
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertIn('rollback a service does not start (wc-console-boot.service)', self.sensor.called('wc-userlayer'))

    def test_a_failure_that_was_there_before_the_update_does_not_block(self):
        # And one that is not ours.
        document = self.confirm_with_failed(['apt-daily-upgrade.service'], before=['apt-daily-upgrade.service'])
        self.assertEqual(document['state'], 'committed')

    def test_without_a_baseline_only_commanders_units_count(self):
        # Staged by an updater that recorded no failed-unit baseline.
        self.assertEqual(self.confirm_with_failed(['apt-daily-upgrade.service'])['state'], 'committed')

    def test_without_a_baseline_a_failed_commander_unit_blocks(self):
        document = self.confirm_with_failed(['wc-console-boot.service'])
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def tailscale_pending(self, enrolled=True):
        self.pending()
        path = self.sensor.state_dir / 'pending-tryboot.json'
        record = json.loads(path.read_text())
        record['baseline']['tailscale'] = {'enrolled': enrolled, 'control_url': 'https://headscale.example.net',
                                           'state': 'connected' if enrolled else 'needs_login'}
        wc.atomic_json(path, record)

    def test_tailscale_still_enrolled_is_part_of_the_commit_decision(self):
        self.trybooted()
        self.tailscale_pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.settings['WC_UPDATE_TAILSCALE_WAIT'] = '0'
        self.sensor.stub('wc-tailscale', message='still enrolled\tok\tconnected on https://headscale.example.net')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertIn('tailscale: still enrolled', [c['name'] for c in document['checks']])
        self.assertEqual(self.sensor.called('wc-tailscale'),
                         ['health --control-url https://headscale.example.net --wait 0'])

    def test_lost_tailscale_is_not_committed_and_asks_for_one_rollback(self):
        self.trybooted()
        self.tailscale_pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.settings['WC_UPDATE_TAILSCALE_WAIT'] = '0'
        self.sensor.stub('wc-tailscale', code=1,
                         message='still enrolled\tFAIL\tit uses control server https://controlplane.tailscale.com, '
                                 'not https://headscale.example.net')
        self.sensor.stub('wc-userlayer', message='')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertTrue(self.sensor.called('wc-userlayer')[-1].startswith('rollback Tailscale did not reconnect'))

    def test_a_silent_or_missing_tailscale_helper_fails_an_enrolled_sensor(self):
        self.trybooted()
        self.tailscale_pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.settings['WC_UPDATE_TAILSCALE'] = str(self.sensor.dir / 'bin/absent')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_tailscale_not_enrolled_before_adds_no_check(self):
        self.trybooted()
        self.tailscale_pending(enrolled=False)
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-tailscale', code=1, message='still enrolled\tFAIL\tnot running')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual(self.sensor.called('wc-tailscale'), [])

    def handed_back_pending(self):
        self.pending()
        path = self.sensor.state_dir / 'pending-tryboot.json'
        record = json.loads(path.read_text())
        record.update(artifact='/data/updates/u.img.xz', sha256='a' * 64, signature='/data/updates/u.img.xz.sig')
        wc.atomic_json(path, record)

    def test_a_trial_staged_without_carry_over_hands_back_and_neither_commits_nor_fails(self):
        self.trybooted()
        self.handed_back_pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', message='{"state": "handing_back", '
                                                 '"message": "Restarting to keep your apps (restart 1 of 2)"}')
        status = self.sensor.state_dir / 'keeping-apps.json'
        wc.atomic_json(status, {'schema': 1, 'state': 'restarting', 'step': 1, 'steps': 2})
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'installing')
        self.assertEqual(document['reason_kind'], 'keeping_apps')
        self.assertEqual(document['keeping_apps']['step'], 1)
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertEqual(self.sensor.called('wc-userlayer'),
                         ['prepare --artifact /data/updates/u.img.xz --sha256 ' + 'a' * 64 +
                          ' --version 1.0.10 --signature /data/updates/u.img.xz.sig'])

    def test_a_failed_hand_back_goes_on_to_the_checks_and_the_one_rollback(self):
        self.trybooted()
        self.handed_back_pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', code=1, message='changes carried\tFAIL\tupdate held: ncdu')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertEqual(self.sensor.called('wc-userlayer')[1:], ['verify', 'rollback your own software did not come back as it was (update held: ncdu)'])

    def test_missing_user_software_is_not_committed_and_asks_for_one_rollback(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', code=1, message='user packages present\tFAIL\tmissing: ncdu 1.20\n'
                                                         'user services as before\tok\t0 units match')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertEqual(self.sensor.called('wc-userlayer'),
                         ['verify', 'rollback your own software did not come back as it was (missing: ncdu 1.20)'])

    def test_a_silent_user_layer_helper_is_a_failure(self):
        self.trybooted()
        self.pending()
        self.sensor.add_radio('wlan0', 'iwlwifi')
        self.sensor.stub('wc-userlayer', code=2, message='')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_a_missing_radio_commits_nothing_at_all(self):
        """The firmware reverting is the whole recovery path: one restart is asked for, nothing is repaired."""
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.trybooted()
        self.pending(radios=('iwlwifi', 'mt7921u'))
        self.sensor.add_radio('wlan0', 'iwlwifi')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertIn('radios present', document['reason'])
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertEqual(self.sensor.called('wc-userlayer')[-1],
                         'rollback a Wi-Fi adapter is missing (mt7921u). If you unplugged it, prepare the update again')
        # And nothing else was run either -- no repair and no retry.
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_a_radio_that_is_slow_to_appear_is_waited_for(self):
        self.trybooted()
        self.pending(radios=('mt7921u',))
        self.sensor.settings['WC_UPDATE_RADIO_WAIT'] = '30'
        late = threading.Timer(1, lambda: self.sensor.add_radio('wlan1', 'mt7921u', phy='phy1'))
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            updater = self.sensor.updater()
            late.start()
            self.assertEqual(updater.cmd_confirm()['state'], 'committed')

    def test_wlanpi_core_not_answering_commits_nothing(self):
        self.trybooted()
        self.pending(radios=())
        self.sensor.settings['WC_UPDATE_CORE_PORT'] = '9'  # discard; nothing listens
        document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertIn('wlanpi-core responding', document['reason'])
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_a_port_that_accepts_but_speaks_no_http_is_not_evidence(self):
        self.trybooted()
        self.pending(radios=())
        with CoreStub(speak_http=False) as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_a_missing_board_model_fails_only_if_it_was_there_before(self):
        self.trybooted()
        self.pending(radios=(), board=True)
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'failed')
        self.assertIn('board identified', document['reason'])
        self.assertEqual(self.sensor.called('commit-current-partition'), [])

    def test_a_non_go_board_is_not_failed_for_having_no_model_file(self):
        self.trybooted()
        self.pending(radios=(), board=False)
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')

    def test_an_ordinary_boot_commits_nothing(self):
        """A healthy start that is no trial. It has to be healthy: otherwise the health checks would be the reason."""
        self.sensor.stub('boot-info', message='{"active_set":"A","default_set":"A"}')
        self.pending(radios=())
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertNotEqual(document['state'], 'committed')

    def test_an_unknown_boot_state_with_no_pending_record_commits_nothing(self):
        """Healthy in every way, except that nothing says a trial happened."""
        self.sensor.settings['WC_UPDATE_BOOT_INFO'] = str(self.sensor.dir / 'bin/absent')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(self.sensor.called('commit-current-partition'), [])
        self.assertNotEqual(document['state'], 'committed')

    def test_a_successful_commit_clears_the_pending_and_staged_records(self):
        self.trybooted()
        self.pending(radios=())
        artifact = self.artifact()
        self.sensor.stage_record(artifact)
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            updater = self.sensor.updater()
            updater.cmd_confirm()
        state = self.sensor.state_dir
        self.assertFalse((state / 'pending-tryboot.json').exists())
        self.assertFalse((state / 'staged.json').exists())

    def test_the_committed_state_shows_the_boot_after_the_commit(self):
        # The status has to show the boot halves as they are after the commit.
        log = self.sensor.calls / 'commit-current-partition'
        path = self.sensor.dir / 'bin/boot-info'
        path.write_text('#!/bin/sh\nif [ -e "%s" ]; then echo \'{"active_set":"B","default_set":"B","is_tryboot":true}\'; '
                        'else echo \'{"active_set":"B","default_set":"A","is_tryboot":true}\'; fi\n' % log)
        path.chmod(0o755)
        self.sensor.settings['WC_UPDATE_BOOT_INFO'] = str(path)
        self.pending(radios=())
        self.sensor.stage_record(self.artifact())
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual((document['boot']['active'], document['boot']['default']), ('B', 'B'))
        self.assertEqual(self.sensor.updater().status()['boot']['default'], 'B')


class StateFile(Base):
    def read(self):
        path = self.sensor.dir / 'run/wlan-commander/update.json'
        self.assertTrue(path.exists(), 'update.json was never written')
        return json.loads(path.read_text())

    def assert_shape(self, document):
        self.assertEqual(document['schema'], wc.SCHEMA)
        self.assertIn(document['state'], wc.STATES)
        for key in ('product', 'installed', 'latest', 'comparison', 'tier', 'artifact',
                    'progress', 'reason', 'auto_download', 'updated_at_ms'):
            self.assertIn(key, document)
        # It must survive a round trip: wc-panel and the app both parse it.
        json.loads(json.dumps(document))

    def test_first_run_with_nothing_on_disk(self):
        document = self.sensor.updater().status()
        self.assert_shape(document)
        self.assertEqual(document['state'], 'idle')
        self.assert_shape(self.read())

    def test_first_run_on_an_image_with_no_release_marker(self):
        (self.sensor.dir / 'etc/wlan-commander-release').unlink()
        document = self.sensor.updater().status()
        self.assert_shape(document)
        self.assertIsNone(document['product'])

    def test_a_corrupt_state_file_is_replaced_not_propagated(self):
        path = self.sensor.dir / 'run/wlan-commander/update.json'
        path.write_text('{"state": "downloa')
        document = self.sensor.updater().status()
        self.assert_shape(document)

    def test_every_state_writes_a_valid_document(self):
        artifact = self.artifact()
        updater = self.sensor.updater()
        seen = set()

        updater.cmd_check(source=catalogue_file(self.sensor))
        seen.add(self.read()['state'])
        self.assert_shape(self.read())

        updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        seen.add(self.read()['state'])
        self.assert_shape(self.read())

        updater.cmd_install(dry_run=True)
        seen.add(self.read()['state'])
        self.assert_shape(self.read())

        self.sensor.stub('verify-artifact.sh', code=1, message='bad')
        self.sensor.updater().cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact))
        seen.add(self.read()['state'])
        self.assert_shape(self.read())
        self.assertIn('failed', seen)

    def test_mid_download_progress_is_valid_json(self):
        body = b'y' * 400_000
        seen = []
        destination = self.sensor.download_dir / 'file.bin'
        updater = self.sensor.updater()
        with Serving(body) as server:
            def progress(done, total, phase):
                updater.write_state('downloading', artifact=str(destination),
                                    progress={'done': done, 'total': total, 'phase': phase})
                seen.append(self.read())
            wc.Download(self.sensor.env(), server.url, destination,
                        expected_size=len(body), progress=progress).run()
        self.assertTrue(seen, 'no progress callbacks fired')
        for document in seen:
            self.assert_shape(document)
            self.assertEqual(document['state'], 'downloading')
            self.assertIsInstance(document['progress']['done'], int)

    def test_a_refusal_state_cannot_be_written_without_a_reason_kind(self):
        """Otherwise the app has to match on English to know whether to retry."""
        updater = self.sensor.updater()
        for state in ('failed', 'downgrade_refused', 'reflash_required'):
            with self.assertRaises(AssertionError, msg=state):
                updater.write_state(state, reason='something went wrong')
            updater.write_state(state, reason='x', reason_kind='y')   # and this is fine

    def test_an_unknown_field_is_a_bug_not_a_silent_drop(self):
        """write_state is the only writer; a typo'd key must not vanish quietly."""
        with self.assertRaises(AssertionError):
            self.sensor.updater().write_state('idle', raesons='typo')


class PartitionLayout(Base):
    """A sensor with the old two-partition layout is an expected case, not an error."""

    def two_partition_unit(self):
        self.sensor.set_layout([1, 2])
        self.sensor.set_mounts([('/', 'ext4', '/dev/mmcblk0p2')])

    def test_the_ab_set_is_recognised(self):
        found = wc.partition_layout(self.sensor.env())
        self.assertTrue(found['ab'], found['detail'])
        self.assertEqual(found['disk'], 'mmcblk0')
        self.assertEqual(found['partitions'], [1, 2, 3, 4, 5, 6, 7])

    def test_a_two_partition_unit_is_recognised_as_not_ab(self):
        self.two_partition_unit()
        found = wc.partition_layout(self.sensor.env())
        self.assertFalse(found['ab'])
        self.assertIn('needs 2,3,5,6', found['detail'])

    def test_a_six_partition_disk_missing_p3_is_not_ab(self):
        """Counting partitions is not enough -- the A/B set has to be the right four."""
        self.sensor.set_layout([1, 2, 4, 5, 6, 7])
        self.assertFalse(wc.partition_layout(self.sensor.env())['ab'])

    def test_an_unreadable_mount_table_is_unknown_never_false(self):
        (self.sensor.dir / 'proc/self/mountinfo').unlink()
        self.assertIsNone(wc.partition_layout(self.sensor.env())['ab'])

    def test_boot_info_overrides_the_sysfs_inference(self):
        self.two_partition_unit()
        self.sensor.stub('boot-info',
                         message='{"active_set":"A","default_set":"A","ab":true}')
        self.assertTrue(self.sensor.updater().layout()['ab'])

    def test_boot_info_reason_is_preferred_to_our_inference(self):
        """It knows the real device names -- including NVMe, where our inference
        only knows what it could derive from the mount table."""
        self.sensor.boot_info_stub(
            '{"active_set":null,"default_set":null,"ab":false,'
            '"ab_reason":"p3 (/dev/nvme0n1p3) does not exist; this is not an A/B layout",'
            '"disk":"/dev/nvme0n1","inactive_root":null}')
        found = self.sensor.updater().layout()
        self.assertFalse(found['ab'])
        self.assertIn('/dev/nvme0n1p3', found['detail'])
        self.assertEqual(found['disk'], '/dev/nvme0n1')

    def test_check_reports_reflash_required_not_update_available(self):
        self.two_partition_unit()
        document = self.sensor.updater().cmd_check(source=catalogue_file(self.sensor))
        self.assertEqual(document['state'], 'reflash_required')
        self.assertEqual(document['reason_kind'], 'no_ab_layout')
        self.assertEqual(document['image_updates'], 'requires_reflash')
        # Here a reflash genuinely IS the remedy, so saying so is correct --
        # and it must not read as "no update exists", which is what it used to.
        self.assert_says(document['reason'], 'reflash', '1.0.10')
        # Still honest about there BEING an update -- Tier 1 can deliver one.
        self.assertEqual(document['comparison'], 'update_available')
        self.assertEqual(document['latest'], '1.0.10')

    def test_an_ab_unit_reports_image_updates_supported(self):
        document = self.sensor.updater().cmd_check(source=catalogue_file(self.sensor))
        self.assertEqual(document['state'], 'update_available')
        self.assertEqual(document['image_updates'], 'supported')

    def test_staging_an_image_on_a_non_ab_unit_refuses_before_hashing(self):
        self.two_partition_unit()
        artifact = self.artifact('go-1.0.10.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['state'], 'reflash_required')
        self.assertEqual(document['reason_kind'], 'no_ab_layout')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        # Before hashing: a sensor that can never apply the image must not spend
        # ten minutes verifying two gigabytes first.
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])
        self.assertIsNone(self.sensor.updater().staged())

    def test_a_non_ab_unit_does_not_download_an_image_it_cannot_stage(self):
        """2 GB over a phone's cellular link, to a unit that can never apply it."""
        self.two_partition_unit()
        body = b'z' * 12
        with Serving(body) as server:
            value = json.loads(json.dumps(CATALOGUE))
            value['wlanpi-go'].update({'download_url': server.url, 'sig_url': server.url,
                                       'sha256': wc.hashlib.sha256(body).hexdigest()})
            document = self.sensor.updater().cmd_download(
                source=catalogue_file(self.sensor, value))
        self.assertEqual(document['state'], 'reflash_required')
        self.assertEqual(list(self.sensor.download_dir.iterdir()), [])
        # Still honest about the version that exists.
        self.assertEqual(document['latest'], '1.0.10')

    def test_a_package_still_installs_on_a_non_ab_unit(self):
        self.two_partition_unit()
        artifact = self.artifact('wlan-commander-sensor_1.0.1_all.deb')
        updater = self.sensor.updater()
        updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.1')
        document = updater.cmd_install()
        self.assertEqual(document['state'], 'committed')
        self.assertEqual(self.sensor.called('wc-install-deb'), [str(artifact)])


class Rollback(Base):
    """A signed OLDER image verifies perfectly. Only the version compare catches it."""

    def stage(self, version, name=None, **kwargs):
        artifact = self.artifact(name or 'go-%s.img.xz' % version)
        return self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version=version, **kwargs)

    def test_an_older_version_is_refused_and_never_flashed(self):
        document = self.stage('1.0.8')     # installed is 1.0.9
        self.assertEqual(document['state'], 'downgrade_refused')
        self.assertEqual(document['reason_kind'], 'downgrade')
        self.assert_says(document['reason'], '1.0.8', '1.0.9', '--allow-downgrade')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])

    def test_allow_downgrade_is_the_only_way_past_it(self):
        document = self.stage('1.0.8', allow_downgrade=True)
        self.assertEqual(document['state'], 'ready')
        self.assertEqual(self.sensor.called('update-alternate-partition'),
                         [str(self.sensor.download_dir / 'go-1.0.8.img.xz')])

    def test_the_installed_version_is_not_restaged_by_accident(self):
        document = self.stage('1.0.9')
        self.assertEqual(document['reason_kind'], 'already_installed')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        self.assertEqual(self.stage('1.0.9', reinstall=True)['state'], 'ready')

    def test_a_newer_version_stages_normally(self):
        self.assertEqual(self.stage('1.0.10')['state'], 'ready')

    def test_staging_records_the_failed_units_baseline(self):
        self.sensor.stub('systemctl', message='apt-daily-upgrade.service loaded failed failed Daily apt upgrade\n')
        self.assertEqual(self.stage('1.0.10')['state'], 'ready')
        record = json.loads((self.sensor.state_dir / 'staged.json').read_text())
        self.assertEqual(record['baseline']['failed_units'], ['apt-daily-upgrade.service'])

    def test_the_install_floor_survives_a_hand_reflash_downwards(self):
        """It ran 1.0.14, was written back to 1.0.9 by hand, and is offered 1.0.10: newer than what is
        installed, older than what it already had.
        """
        wc.raise_install_floor(self.sensor.env(), '1.0.14')
        document = self.stage('1.0.10')
        self.assertEqual(document['reason_kind'], 'below_install_floor')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        self.assertEqual(self.stage('1.0.10', allow_downgrade=True)['state'], 'ready')

    def test_the_floor_only_ever_rises(self):
        env = self.sensor.env()
        wc.raise_install_floor(env, '1.0.14')
        wc.raise_install_floor(env, '1.0.9')
        self.assertEqual(wc.install_floor(env), '1.0.14')
        wc.raise_install_floor(env, '1.0.20')
        self.assertEqual(wc.install_floor(env), '1.0.20')

    def test_the_floor_is_recorded_only_after_a_successful_commit(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact, version='1.0.10')
        self.sensor.updater().cmd_install()          # tryboot issued, not committed
        self.assertIsNone(wc.install_floor(self.sensor.env()))
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A"}')
        wc.atomic_json(self.sensor.state_dir / 'pending-tryboot.json',
                       {'version': '1.0.10', 'baseline': {'radios': [],
                                                          'board_identified': False}})
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            self.sensor.updater().cmd_confirm()
        self.assertEqual(wc.install_floor(self.sensor.env()), '1.0.10')

    def test_a_catalogue_that_went_backwards_leaves_a_trace(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['version'] = '1.0.2'
        document = self.sensor.updater().cmd_check(
            source=catalogue_file(self.sensor, value))
        # Nothing was refused, so it does not read as an error; but it is not the
        # same as "you have what is published" either.
        self.assertEqual((document['comparison'], document['reason_kind']), ('newer', 'newer_than_published'))


class AdvertisedVersion(Base):
    """"Did we produce this?" is not "is this the version that was asked for?"."""

    def test_a_filename_naming_another_version_is_refused(self):
        artifact = self.artifact('wlan-commander-go-v1.0.9.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.14')
        self.assertEqual(document['reason_kind'], 'version_mismatch')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_an_artifact_with_no_version_in_its_name_is_not_blocked(self):
        artifact = self.artifact('image.img.xz')
        self.assertEqual(self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.14')['state'],
            'ready')

    def test_an_unversioned_push_takes_its_version_from_the_filename(self):
        """Otherwise a phone pushing a file with no --version bypasses every
        rollback check, because they all need a candidate version to compare."""
        artifact = self.artifact('wlan-commander-go-v1.0.8.img.xz')   # older than 1.0.9
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact))       # no version given
        self.assertEqual(document['reason_kind'], 'downgrade')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_a_push_naming_no_version_anywhere_is_staged_with_a_warning(self):
        artifact = self.artifact('image.img.xz')
        logged = []
        updater = wc.Updater(self.sensor.env(), log=logged.append)
        self.assertEqual(updater.cmd_stage(artifact=artifact,
                                           sha256=wc.sha256_file(artifact))['state'], 'ready')
        self.assertTrue(any('rollback checks' in line for line in logged), logged)

    def test_filename_version_extraction(self):
        self.assertEqual(wc.filename_version('wlan-commander-go-v1.0.14.img.xz'), '1.0.14')
        self.assertEqual(wc.filename_version('go_1.0.9.img.gz'), '1.0.9')
        self.assertIsNone(wc.filename_version('image.img.xz'))
        self.assertIsNone(wc.filename_version('go-2026.09.07+1876915.bin'))

    def test_the_flashed_partition_is_read_back_and_must_agree(self):
        # The partition really holds 1.0.9 while the catalogue advertised 1.0.14.
        # sha256 and signature are both self-consistent and both correct; this is
        # the only check in the design that sees the discrepancy.
        self.sensor.boot_info_stub('{"active_set":"A","default_set":"A"}',
                                   inactive_release='1.0.9')
        artifact = self.artifact('image.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.14')
        self.assertEqual(document['state'], 'failed')
        self.assertEqual(document['reason_kind'], 'version_mismatch')
        # It was flashed -- that is unavoidable, the marker is only readable
        # afterwards -- but it is NOT recorded as staged, so nothing can install it.
        self.assertEqual(len(self.sensor.called('update-alternate-partition')), 1)
        self.assertIsNone(self.sensor.updater().staged())

    def test_a_matching_partition_is_recorded_as_confirmed(self):
        self.sensor.boot_info_stub('{"active_set":"A","default_set":"A"}',
                                   inactive_release='1.0.14')
        artifact = self.artifact('image.img.xz')
        updater = self.sensor.updater()
        self.assertEqual(updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                           version='1.0.14')['state'], 'ready')
        self.assertEqual(updater.staged()['staged_marker'], '1.0.14')

    def test_wc_update_never_mounts_the_spare_itself(self):
        """update-alternate-partition and tryboot-alternate both REFUSE while the
        inactive set is mounted, so a mount that outlives its reader turns into a
        baffling refusal mid-install. The read is delegated, not guarded."""
        self.sensor.boot_info_stub('{"active_set":"A","default_set":"A"}',
                                   inactive_release='1.0.14')
        artifact = self.artifact('image.img.xz')
        self.sensor.updater().cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                        version='1.0.14')
        self.assertIn('--inactive-release', self.sensor.called('boot-info'))
        self.assertFalse((self.sensor.state_dir / 'verify-mnt').exists())

    def test_a_boot_info_too_old_to_answer_is_unverified_not_a_refusal(self):
        self.sensor.boot_info_stub('{"active_set":"A","default_set":"A"}', release_exit=127)
        artifact = self.artifact('image.img.xz')
        updater = self.sensor.updater()
        self.assertEqual(updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                           version='1.0.14')['state'], 'ready')
        staged = updater.staged()
        self.assertIsNone(staged['staged_marker'])
        self.assertIn('does not support --inactive-release', staged['staged_marker_detail'])

    def test_a_spare_with_no_marker_is_unverified_not_a_refusal(self):
        self.sensor.boot_info_stub('{"active_set":"A","default_set":"A"}', release_exit=2)
        artifact = self.artifact('image.img.xz')
        updater = self.sensor.updater()
        self.assertEqual(updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                           version='1.0.14')['state'], 'ready')
        self.assertIn('no release marker', updater.staged()['staged_marker_detail'])


class VerifierExitCodes(Base):
    """Five, eight and three send a person down three different paths."""

    def stage_with(self, code, message):
        self.sensor.stub('verify-artifact.sh', code=code, message=message)
        artifact = self.artifact('image.img.xz')
        return self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')

    def test_exit_5_is_a_bad_download_and_says_so(self):
        document = self.stage_with(5, 'FAIL: pinned-key signature did not verify')
        self.assertEqual(document['reason_kind'], 'signature_invalid')
        self.assertIn('signature verification failed', document['reason'])

    def test_exit_8_says_retrying_will_not_help(self):
        document = self.stage_with(
            8, 'FAIL: artifact is intact but signed by a key this image does not pin (2 pinned)')
        self.assertEqual(document['reason_kind'], 'key_too_old')
        self.assert_says(document['reason'], 'too old', 'will not help')
        # The distinction that matters: this must not read as a corrupt download.
        # Retrying will fail forever, and the remedy is a newer image.
        self.assert_never_says(document['reason'], 'corrupt', 'damaged')

    def test_exit_3_blames_the_image_not_the_download(self):
        document = self.stage_with(3, 'FAIL: pinned signing key not found')
        self.assertEqual(document['reason_kind'], 'image_cannot_verify')
        self.assert_says(document['reason'], 'image is broken', 'not the download')

    def test_exit_6_is_a_chain_failure_with_a_trusted_clock(self):
        self.assertEqual(self.stage_with(6, 'FAIL: chain did not verify')['reason_kind'],
                         'chain_invalid')

    def test_a_missing_verifier_fails_closed(self):
        self.sensor.settings['WC_UPDATE_VERIFIER'] = str(self.sensor.dir / 'bin/absent')
        artifact = self.artifact('image.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['reason_kind'], 'verifier_missing')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_the_catalogue_digest_is_handed_to_the_verifier(self):
        """Without it, a unit that merely failed to fetch the .p7 is told its
        download is corrupt and retries 2 GB forever."""
        recorder = self.sensor.dir / 'bin' / 'verify-artifact.sh'
        recorder.write_text('#!/bin/sh\nprintf \'%s\\n\' "$WC_EXPECTED_SHA256" > "{out}"\n'
                            'echo OK\n'.format(out=self.sensor.dir / 'seen-digest'))
        recorder.chmod(0o755)
        artifact = self.artifact('image.img.xz')
        digest = wc.sha256_file(artifact)
        self.sensor.updater().cmd_stage(artifact=artifact, sha256=digest, version='1.0.10')
        self.assertEqual((self.sensor.dir / 'seen-digest').read_text().strip(), digest)

    def test_an_unevidenced_failure_does_not_claim_the_file_is_damaged(self):
        document = self.stage_with(5, 'FAIL: pinned-key signature did not verify for x '
                                      '(no sha256 or PKCS#7 supplied, so corruption and an '
                                      'untrusted signing key cannot be told apart)')
        self.assertEqual(document['reason_kind'], 'signature_unevidenced')
        # It must not claim damage it can't prove, in either direction.
        self.assert_says(document['reason'], 'nothing to say')
        self.assert_never_claims_damage(document['reason'])

    def test_a_timeout_is_not_a_verification_failure(self):
        """Reporting a slow disk as a signature problem sends someone hunting a
        security bug that does not exist."""
        slow = self.sensor.dir / 'bin' / 'verify-artifact.sh'
        slow.write_text('#!/bin/sh\nsleep 30\n')
        slow.chmod(0o755)
        self.sensor.settings['WC_UPDATE_VERIFY_TIMEOUT_BASE'] = '1'
        artifact = self.artifact('image.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['reason_kind'], 'verify_timeout')
        self.assert_says(document['reason'], 'unverified rather than bad')
        # A slow disk reported as a signature problem sends someone hunting a
        # security bug that does not exist.
        self.assert_never_says(document['reason'], 'invalid', 'corrupt', 'tamper')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_the_verify_budget_scales_with_the_artifact(self):
        """A fixed limit is too short for a large image on a slow card. The rate is turned down here instead of
        writing a large file.
        """
        self.sensor.settings['WC_UPDATE_VERIFY_BYTES_PER_SECOND'] = '1'
        env = self.sensor.env()
        small = self.artifact('small.img.xz', body=b'x' * 10)
        big = self.artifact('big.img.xz', body=b'x' * 4000)
        self.assertEqual(wc.verify_timeout_for(env, small), 130)
        self.assertEqual(wc.verify_timeout_for(env, big), 4120)

    def test_the_ok_line_is_recorded_verbatim(self):
        note = ('OK: pinned-key signature valid (key 02-new.pub sha256:c0175a03c06ae25c); '
                'chain verified (CN=WLAN Commander, O=Example)')
        self.sensor.stub('verify-artifact.sh', code=0, message=note)
        artifact = self.artifact('image.img.xz')
        updater = self.sensor.updater()
        document = updater.cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact),
                                     version='1.0.10')
        # The fingerprint is how an operator tells a pre-rotation unit from a
        # post-rotation one during a key rollout; a summarised line loses it.
        self.assertEqual(document['verify_note'], note)
        self.assertEqual(updater.staged()['verify_note'], note)

    def test_a_clock_free_pass_is_still_a_pass(self):
        """The whole reason for the pinned/chain split. Never re-gate it here."""
        self.sensor.stub('verify-artifact.sh', code=0, message=(
            'OK: pinned-key signature valid (key 01.pub sha256:aaaa); '
            'chain unverified (no trusted clock)'))
        artifact = self.artifact('image.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['state'], 'ready')
        self.assertIn('no trusted clock', document['verify_note'])


class TrialInProgress(Base):
    """Staging beside a running trial, and after one that was committed earlier in the same start."""
    TRIAL = '{"active_set":"B","default_set":"A","is_tryboot":true,"ab":true,"inactive_root":"/dev/mmcblk0p5"}'
    COMMITTED_THIS_BOOT = '{"active_set":"A","default_set":"A","is_tryboot":true,"ab":true,"inactive_root":"/dev/mmcblk0p6"}'

    def test_check_says_so_before_anything_is_uploaded(self):
        self.sensor.boot_info_stub(self.TRIAL)
        document = self.sensor.updater().cmd_check(source=catalogue_file(self.sensor))
        self.assertEqual(document['reason_kind'], 'trial_in_progress')
        self.assertEqual(document['state'], 'prerequisite_required')
        self.assert_says(document['reason'], 'being tried', 'restart')
        self.assertEqual(document['latest'], '1.0.10')

    def test_stage_refuses_before_hashing_and_never_reads_as_a_flash_failure(self):
        self.sensor.boot_info_stub(self.TRIAL)
        artifact = self.artifact('go-1.0.10.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'trial_in_progress'))
        self.assert_never_says(document['reason'], 'flash', 'partition failed')
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])

    def test_a_trial_committed_this_boot_stages_normally(self):
        self.sensor.boot_info_stub(self.COMMITTED_THIS_BOOT)
        check = self.sensor.updater().cmd_check(source=catalogue_file(self.sensor))
        self.assertEqual((check['state'], check['reason_kind']), ('update_available', None))
        artifact = self.artifact('go-1.0.10.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['state'], 'ready')
        self.assertEqual(self.sensor.called('update-alternate-partition'), [str(artifact)])

    def test_an_older_helper_refusing_a_committed_trial_asks_for_one_restart(self):
        self.sensor.boot_info_stub(self.COMMITTED_THIS_BOOT)
        self.sensor.stub('update-alternate-partition', code=1,
                         message='wc-ab: finish or revert the current trial before staging')
        artifact = self.artifact('go-1.0.10.img.xz')
        document = self.sensor.updater().cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'restart_required'))
        self.assert_says(document['reason'], 'Restart the sensor once')

    def test_install_over_a_running_trial_is_not_a_tryboot_failure(self):
        artifact = self.artifact('go-1.0.10.img.xz')
        self.sensor.stage_record(artifact)
        self.sensor.boot_info_stub(self.TRIAL)
        self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: a trial is already active')
        document = self.sensor.updater().cmd_install(force=True)
        self.assertEqual(document['reason_kind'], 'trial_in_progress')


class StagedReverification(Base):
    def test_the_signature_is_rechecked_at_install_time(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact)
        self.sensor.stub('verify-artifact.sh', code=8,
                         message='FAIL: signed by a key this image does not pin')
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'ready')
        self.assertIn('staged signature still verifies', document['reason'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_a_still_valid_signature_does_not_block_the_install(self):
        artifact = self.artifact()
        self.sensor.stage_record(artifact)
        document = self.sensor.updater().cmd_install()
        self.assertEqual(document['state'], 'installing')
        names = [c['name'] for c in document['checks']]
        self.assertIn('staged signature still verifies', names)


class DownloadLocation(Base):
    def test_a_ram_disk_download_directory_is_refused(self):
        """An image in RAM would take half of it."""
        self.sensor.set_mounts([('/', 'ext4', '/dev/mmcblk0p5'),
                                ('/data', 'tmpfs', 'tmpfs')])
        destination = self.sensor.download_dir / 'file.bin'
        with Serving(b'x' * 10) as server:
            with self.assertRaises(wc.Failure) as caught:
                wc.Download(self.sensor.env(), server.url, destination, expected_size=10,
                            logical_dir='/data/updates').run()
        self.assertEqual(caught.exception.kind, 'download_dir_is_ram')
        self.assertFalse(destination.exists())

    def test_an_ordinary_filesystem_is_allowed(self):
        destination = self.sensor.download_dir / 'file.bin'
        with Serving(b'x' * 10) as server:
            wc.Download(self.sensor.env(), server.url, destination, expected_size=10,
                        logical_dir='/data/updates').run()
        self.assertTrue(destination.exists())

    def test_the_longest_matching_mount_point_wins(self):
        self.sensor.set_mounts([('/', 'ext4', '/dev/mmcblk0p5'),
                                ('/data', 'ext4', '/dev/mmcblk0p7'),
                                ('/data/updates', 'tmpfs', 'tmpfs')])
        self.assertEqual(wc.mount_entry(self.sensor.env(), '/data/updates')[1], 'tmpfs')
        self.assertEqual(wc.mount_entry(self.sensor.env(), '/data/other')[1], 'ext4')

    def test_progress_reports_flushing_after_the_last_byte_arrives(self):
        """The card is slower than the network: 100 % received is not finished."""
        phases = []
        destination = self.sensor.download_dir / 'file.bin'
        with Serving(b'q' * 300_000) as server:
            wc.Download(self.sensor.env(), server.url, destination, expected_size=300_000,
                        progress=lambda d, t, phase: phases.append(phase)).run()
        self.assertIn('receiving', phases)
        self.assertEqual(phases[-1], 'complete')
        self.assertEqual(phases[-2], 'flushing')


class ChainSignature(Base):
    def test_shipped_config_checks_the_authenticated_core_route(self):
        # The real service answers 500 at / and 401 at its API. The delivered settings are loaded here, not
        # only the defaults in the code.
        config = Path(__file__).resolve().parents[2] / 'source-codes/kali-arm/bsp/configs/wc-update.default'
        for line in config.read_text().splitlines():
            if line.startswith('WC_UPDATE_CORE_') and '=' in line:
                key, value = line.split('=', 1)
                self.sensor.settings[key] = value

        class RouteHandler(OkHandler):
            def do_GET(self):
                self.send_response(401 if self.path == '/api/v1/system/device/model' else 500)
                self.send_header('Content-Length', '0')
                self.end_headers()

        server = MinimalHTTP(('127.0.0.1', 0), RouteHandler)
        threading.Thread(target=server.serve, daemon=True).start()
        try:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(server.server_address[1])
            self.sensor.settings['WC_UPDATE_CORE_WAIT'] = '0'
            ok, detail = wc.core_responding(self.sensor.env())
            self.assertTrue(ok, detail)
        finally:
            server.shutdown()
            server.server_close()

    def test_a_500_from_core_is_not_health(self):
        """A 500 proves only that something listens. 401 is fine: routes and sign-in work."""
        for status, healthy in (('200 OK', True), ('401 Unauthorized', True),
                                ('404 Not Found', True),
                                ('500 Internal Server Error', False),
                                ('503 Service Unavailable', False)):
            with CoreStub(status=status) as core:
                self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
                ok, detail = wc.core_responding(self.sensor.env())
            self.assertEqual(ok, healthy, '%s -> %s (%s)' % (status, ok, detail))

    def test_confirm_on_an_ordinary_boot_does_not_inherit_a_failed_check(self):
        """A catalogue that can't be reached must not make wc-update-confirm.service count as failed. Then
        nobody would notice when it really fails.
        """
        # Both ways to do nothing: active == default (an ordinary start), and an unknown state with nothing
        # pending. Each case needs its own helper, or the second would test the first again.
        for label, stub, code in (
                ('ordinary boot', '{"active_set":"A","default_set":"A"}', 0),
                ('state unknown', 'boot-info: cannot determine the set', 1)):
            self.sensor.stub('boot-info', code=code, message=stub)
            updater = self.sensor.updater()
            updater.write_state('failed', reason='catalogue fetch failed: HTTP Error 403',
                                reason_kind='catalogue_unreachable')
            document = updater.cmd_confirm()
            self.assertNotEqual(document['state'], 'failed', '%s: %s' % (label, document))
            self.assertEqual(document['reason_kind'], 'nothing_to_confirm',
                             '%s: %s' % (label, document))

    def test_a_boot_that_discards_the_staged_image_does_not_leave_ready_behind(self):
        """After a power cut in the trial the old version is back and the prepared update is gone. "ready"
        would offer a button that can't work.
        """
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"B"}')
        updater = self.sensor.updater()
        updater.staged_file.parent.mkdir(parents=True, exist_ok=True)
        updater.staged_file.write_text(json.dumps({'version': '2.1.42', 'tier': 'image'}))
        updater.write_state('ready', tier='image', latest='2.1.42')
        updater.cmd_confirm()
        self.assertFalse(updater.staged_file.exists())
        persisted = json.loads(self.sensor.env().runtime_state.read_text())
        self.assertEqual(persisted['state'], 'idle', persisted)
        self.assertEqual(persisted['reason_kind'], 'staged_discarded', persisted)

    def test_an_ordinary_boot_with_nothing_staged_leaves_the_state_alone(self):
        """The other half: the fix must not rewrite update.json on every boot."""
        self.sensor.stub('boot-info', message='{"active_set":"A","default_set":"A"}')
        updater = self.sensor.updater()
        updater.write_state('idle', reason='before', reason_kind='nothing_to_confirm')
        before = self.sensor.env().runtime_state.read_text()
        updater.cmd_confirm()
        self.assertEqual(self.sensor.env().runtime_state.read_text(), before)

    def test_every_fetch_identifies_itself(self):
        """The server in front of the catalogue refuses Python's default agent with 403."""
        body = b'z' * 12
        with Serving(body) as server:
            value = self.catalogue_served(body, {'download_url': server.url,
                                                 'sig_url': server.url})
            # Both requests, because they are separate code: the download and the catalogue.
            self.sensor.updater().cmd_download(
                source=catalogue_file(self.sensor, value))
            downloads = len(server.server.seen_agents)
            catalogue = json.dumps(self.catalogue_served(body)).encode()
            with Serving(catalogue) as cat:
                try:
                    self.sensor.updater().cmd_check(source=cat.url)
                except Exception:
                    pass
                agents = list(server.server.seen_agents) + list(cat.server.seen_agents)
                self.assertTrue(cat.server.seen_agents,
                                'the catalogue was never fetched over HTTP')
        self.assertTrue(downloads, 'the artifact server was never asked for anything')
        for ua in agents:
            self.assertIsNotNone(ua, 'a request carried no User-Agent at all')
            self.assertNotIn('python-urllib', ua.lower(),
                             'the default agent is the one that gets 403d: %r' % ua)

    def catalogue_served(self, body, extra=None):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['sha256'] = wc.hashlib.sha256(body).hexdigest()
        value['wlanpi-go'].update(extra or {})
        return value

    def test_the_p7_is_fetched_when_the_catalogue_offers_one(self):
        body = b'z' * 12
        with Serving(body) as server:
            value = self.catalogue_served(body, {
                'download_url': server.url, 'sig_url': server.url,
                'sig_chain_url': server.url})
            document = self.sensor.updater().cmd_download(
                source=catalogue_file(self.sensor, value))
        self.assertEqual(document['state'], 'downloaded')
        self.assertTrue(Path(document['artifact'] + '.p7').exists())

    def test_a_missing_p7_is_not_a_download_failure(self):
        body = b'z' * 12
        with Serving(body) as server:
            value = self.catalogue_served(body, {
                'download_url': server.url, 'sig_url': server.url,
                'sig_chain_url': 'http://127.0.0.1:9/nope.p7'})
            document = self.sensor.updater().cmd_download(
                source=catalogue_file(self.sensor, value))
        self.assertEqual(document['state'], 'downloaded')
        self.assertFalse(Path(document['artifact'] + '.p7').exists())


class Daemon(Base):
    def test_one_cycle_checks_and_never_installs(self):
        self.sensor.settings['WC_UPDATE_AUTO_DOWNLOAD'] = 'off'
        document = self.sensor.updater().cmd_daemon(
            60, source=catalogue_file(self.sensor), once=True)
        self.assertEqual(document['state'], 'update_available')
        for helper in ('update-alternate-partition', 'tryboot-alternate',
                       'commit-current-partition', 'wc-install-deb'):
            self.assertEqual(self.sensor.called(helper), [], helper)

    def test_auto_download_fetches_but_still_never_installs(self):
        body = b'z' * 12
        with Serving(body) as server:
            value = json.loads(json.dumps(CATALOGUE))
            value['wlanpi-go']['download_url'] = server.url
            value['wlanpi-go']['sig_url'] = server.url
            value['wlanpi-go']['sha256'] = wc.hashlib.sha256(body).hexdigest()
            document = self.sensor.updater().cmd_daemon(
                60, source=catalogue_file(self.sensor, value), once=True)
        self.assertEqual(document['state'], 'downloaded')
        self.assertTrue(Path(document['artifact']).exists())
        self.assertTrue(Path(document['artifact'] + '.sig').exists())
        # Downloaded is not staged: nothing was verified and nothing was flashed.
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        self.assertEqual(self.sensor.called('verify-artifact.sh'), [])

    def test_an_unreachable_catalogue_is_reported_not_fatal(self):
        document = self.sensor.updater().cmd_daemon(
            60, source=str(self.sensor.dir / 'absent.json'), once=True)
        self.assertEqual(document['state'], 'failed')
        self.assertIn('catalogue not readable', document['reason'])



class FaultyHandler(http.server.BaseHTTPRequestHandler):
    """Serves server.body, with the fault the test asked for in server.fault."""
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def do_GET(self):
        server, name = self.server, self.path.rsplit('/', 1)[-1]
        server.requests.append((name, self.headers.get('Range')))
        fault = server.fault if server.only is None or name.endswith(server.only) else None
        if fault == 'redirect' and 'moved' not in self.path:
            self.send_response(302)
            self.send_header('Location', '/moved/' + name)
            self.send_header('Content-Length', '0')
            return self.end_headers()
        body = server.files.get(name.rsplit('.', 1)[-1], server.body)
        start = 0
        if self.headers.get('Range'):
            start = int(self.headers['Range'].split('=', 1)[1].split('-', 1)[0])
        if start and start >= len(body):
            self.send_response(416)
            self.send_header('Content-Length', '0')
            return self.end_headers()
        if fault == 'portal':
            page = b'<html>Sign in to this network</html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(page)))
            self.end_headers()
            return self.wfile.write(page)
        if fault == 'endless':
            self.send_response(200)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            try:
                for _ in range(400):
                    self.wfile.write(b'e' * 65536)
                    server.sent += 65536
            except OSError:
                pass
            return
        chunk = body[start:]
        self.send_response(206 if start else 200)
        if start:
            begin = start + 1 if fault == 'wrong-range' else start
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (begin, len(body) - 1, len(body)))
        if fault == 'bad-chunk':
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(b'10\r\nhalf')
            self.close_connection = True
            return
        self.send_header('Content-Length', str(len(chunk)))
        self.end_headers()
        if fault in ('drop', 'reset'):
            self.wfile.write(chunk[:len(chunk) // 2])
            self.wfile.flush()
            self.close_connection = True
            if fault == 'drop':
                return
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            return self.connection.close()
        self.wfile.write(chunk)


class DownloadsThatGoWrong(Base):
    """What a real network does to a 1 GB download, and what must be left on the card."""

    NAME = 'wlan-commander-go-1.0.10-ota.img.xz'

    def setUp(self):
        super().setUp()
        self.body = bytes(range(256)) * 400
        self.server = StubServer(('127.0.0.1', 0), FaultyHandler)
        self.server.daemon_threads = True
        self.server.body, self.server.files = self.body, {'sig': b's' * 384, 'p7': b'p' * 900}
        self.server.fault = self.server.only = None
        self.server.requests, self.server.sent = [], 0
        threading.Thread(target=self.server.serve, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.destination = self.sensor.download_dir / self.NAME
        self.partial = self.destination.with_name(self.NAME + '.part')

    def catalogue(self, **fields):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go'].update(
            download_url='http://127.0.0.1:%d/%s' % (self.server.server_address[1], self.NAME),
            sig_url='http://127.0.0.1:%d/%s.sig' % (self.server.server_address[1], self.NAME),
            sha256=wc.hashlib.sha256(self.body).hexdigest(), size_bytes=len(self.body))
        value['wlanpi-go'].update(fields)
        return catalogue_file(self.sensor, value)

    def cycle(self, **fields):
        return self.sensor.updater().cmd_daemon(60, source=self.catalogue(**fields), once=True)

    def images_asked_for(self):
        return [r for name, r in self.server.requests if name.endswith('.xz')]

    def test_a_complete_download_is_not_fetched_again_every_cycle(self):
        # It was: 1 GB every six hours, for as long as the owner did not install it.
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(len(self.images_asked_for()), 1)

    def test_a_staged_update_stays_ready_and_is_not_fetched_again(self):
        self.cycle()
        updater = self.sensor.updater()
        updater.cmd_stage(source=self.catalogue())
        self.assertEqual(self.cycle()['state'], 'ready')
        self.assertEqual(len(self.images_asked_for()), 1)

    def test_a_connection_lost_partway_is_resumed_on_the_next_try(self):
        self.server.fault, self.server.only = 'drop', '.xz'
        document = self.cycle()
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'short_download'))
        have = self.partial.stat().st_size
        self.assertGreater(have, 0)
        self.server.fault = None
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.images_asked_for()[-1], 'bytes=%d-' % have)
        self.assertEqual(self.destination.read_bytes(), self.body)

    def test_a_broken_reply_does_not_stop_the_service(self):
        # http.client raises HTTPException, which is not an OSError.
        self.server.fault = 'bad-chunk'
        self.assertEqual(self.cycle()['reason_kind'], 'download_failed')

    def test_a_reset_connection_is_a_reason_and_not_a_traceback(self):
        self.server.fault, self.server.only = 'reset', '.xz'
        self.sensor.write_config()
        self.assertEqual(wc.main(['--root', str(self.sensor.dir), '--catalogue', self.catalogue(), 'download']), 1)

    def test_a_sign_in_page_is_never_kept_as_part_of_the_update(self):
        self.partial.write_bytes(self.body[:5000])
        self.server.fault = 'portal'
        document = self.cycle()
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'not_the_update'))
        self.assert_says(document['reason'], 'web page')
        # What was already fetched is still good, and the next try goes on from it.
        self.assertEqual(self.partial.read_bytes(), self.body[:5000])
        self.server.fault = None
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.destination.read_bytes(), self.body)

    def test_a_sign_in_page_is_never_kept_as_the_signature(self):
        self.server.fault, self.server.only = 'portal', '.sig'
        self.assertEqual(self.cycle()['reason_kind'], 'not_the_update')
        self.assertFalse(self.destination.with_name(self.NAME + '.sig').exists())
        self.server.fault = None
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(len(self.images_asked_for()), 1)

    def test_a_reply_without_an_end_does_not_fill_the_card(self):
        for only, limit in (('.xz', len(self.body) + 1024 * 1024), ('.sig', 1024 * 1024)):
            self.server.fault, self.server.only, self.server.sent = 'endless', only, 0
            document = self.cycle()
            self.assertEqual((document['state'], document['reason_kind']), ('failed', 'not_the_update'), only)
            left = sum(p.stat().st_size for p in self.sensor.download_dir.iterdir())
            self.assertLessEqual(left, limit, only)
            self.assertFalse(list(self.sensor.download_dir.glob('*%s.part' % only)), only)

    def test_the_wrong_bytes_are_deleted_and_never_called_downloaded(self):
        self.server.body = b'X' * len(self.body)
        document = self.cycle()
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'hash_mismatch'))
        self.assertEqual([p.name for p in self.sensor.download_dir.iterdir()], [])
        self.server.body = self.body
        self.assertEqual(self.cycle()['state'], 'downloaded')

    def test_a_release_that_was_published_wrongly_is_not_fetched_for_ever(self):
        self.server.body = b'X' * len(self.body)
        updater = self.sensor.updater()
        wrong = self.catalogue()
        for _ in range(5):
            self.assertEqual(updater.cmd_daemon(60, source=wrong, once=True)['reason_kind'], 'hash_mismatch')
        self.assertEqual(len(self.images_asked_for()), 2)
        right = self.catalogue(sha256=wc.hashlib.sha256(self.server.body).hexdigest())
        self.assertEqual(updater.cmd_daemon(60, source=right, once=True)['state'], 'downloaded')

    def test_a_partial_of_other_bytes_is_not_a_failure_for_ever(self):
        # The file was replaced on the server under the same name, partway.
        self.partial.write_bytes(b'Y' * 5000)
        self.assertEqual(self.cycle()['reason_kind'], 'hash_mismatch')
        self.assertEqual(self.cycle()['state'], 'downloaded')

    def test_a_reply_from_another_place_in_the_file_is_not_appended(self):
        self.partial.write_bytes(self.body[:5000])
        self.server.fault = 'wrong-range'
        self.assertEqual(self.cycle()['reason_kind'], 'download_failed')
        self.assertFalse(self.partial.exists())

    def test_a_longer_or_shorter_file_on_the_server(self):
        self.server.body = self.body + b'more'
        self.assertEqual(self.cycle()['reason_kind'], 'not_the_update')
        self.assertFalse(self.partial.exists())
        self.server.body = self.body[:-9]
        self.assertEqual(self.cycle()['reason_kind'], 'not_the_update')

    def test_a_partial_the_server_cannot_continue_is_dropped(self):
        self.partial.write_bytes(self.body[:-1])
        self.server.body = self.body[:100]
        self.assertEqual(self.cycle()['state'], 'failed')
        self.assertFalse(self.partial.exists())

    def test_a_redirect_is_followed(self):
        # GitHub answers every download with one. The place to go on from must survive it.
        self.partial.write_bytes(self.body[:5000])
        self.server.fault = 'redirect'
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.images_asked_for(), ['bytes=5000-'] * 2)
        self.assertEqual(self.destination.read_bytes(), self.body)

    def test_a_full_card_frees_what_the_attempt_used(self):
        real = open

        class Full:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                self.stream.close()

            def write(self, _block):
                self.stream.write(b'some')
                raise OSError(wc.errno.ENOSPC, 'No space left on device')

        def opening(path, *args, **kwargs):
            stream = real(path, *args, **kwargs)
            return Full(stream) if str(path).endswith('.xz.part') else stream
        with mock.patch.object(wc, 'open', opening, create=True):
            document = self.cycle()
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'no_space'))
        self.assertEqual(list(self.sensor.download_dir.iterdir()), [])

    def test_two_downloads_at_once_do_not_write_into_one_file(self):
        first = self.sensor.updater()
        with first.only_one('download'):
            document = self.sensor.updater().cmd_download(source=self.catalogue())
        self.assertNotEqual(document['state'], 'downloaded')
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.cycle()['state'], 'downloaded')

    def test_a_file_the_phone_put_there_is_used_when_it_is_the_update(self):
        self.destination.write_bytes(self.body)
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.images_asked_for(), [])

    def test_a_file_the_phone_is_still_sending_is_left_alone(self):
        self.destination.write_bytes(self.body[:7000])
        self.assertEqual(self.cycle()['state'], 'update_available')
        # Whoever pressed a button for it is told why nothing is downloaded.
        reply = self.sensor.updater().cmd_download(source=self.catalogue())
        self.assertEqual((reply['state'], reply['reason_kind']), ('update_available', 'still_arriving'))
        self.assertIsNone(self.sensor.updater().status()['reason_kind'])
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.destination.read_bytes(), self.body[:7000])

    def test_a_file_changed_after_it_was_checked_is_checked_again(self):
        self.cycle()
        self.destination.write_bytes(b'Z' * len(self.body))
        os.utime(self.destination, (time.time() - 7200,) * 2)
        self.assertEqual(self.cycle()['state'], 'downloaded')
        self.assertEqual(self.destination.read_bytes(), self.body)


class BadCatalogues(Base):
    """The service must live through anything the network hands it as a catalogue."""

    def test_no_catalogue_stops_the_service(self):
        entry = CATALOGUE['wlanpi-go']
        for name, value in (
                ('a list', []), ('a number', 7), ('null', None), ('text', 'x'),
                ('entry is a list', {'wlanpi-go': [1]}), ('entry is null', {'wlanpi-go': None}),
                ('version is a number', {'wlanpi-go': dict(entry, version=2)}),
                ('version is empty', {'wlanpi-go': dict(entry, version='')}),
                ('known_versions is a number', {'wlanpi-go': dict(entry, version='next', known_versions=5)}),
                ('known_versions is an object', {'wlanpi-go': dict(entry, version='next', known_versions={'a': 1})}),
                ('minimum is a list', {'wlanpi-go': dict(entry, minimum_supported_version=['1'])}),
                ('no url', {'wlanpi-go': dict(entry, download_url=None)}),
                ('url is not the web', {'wlanpi-go': dict(entry, download_url='file:///etc/shadow')}),
                ('url is broken', {'wlanpi-go': dict(entry, download_url='http://[')}),
                ('url has no name', {'wlanpi-go': dict(entry, download_url='http://127.0.0.1:9/..')}),
                ('size is text', {'wlanpi-go': dict(entry, size_bytes='12')}),
                ('size is negative', {'wlanpi-go': dict(entry, size_bytes=-4)}),
                ('hash is a number', {'wlanpi-go': dict(entry, sha256=12)}),
                ('bridge is text', {'kernel_bridge': 'x', 'wlanpi-go': dict(entry, kernel_bridge='x')}),
                ('channel is a list', {'wlanpi-go': dict(entry, channel=['stable'])})):
            self.sensor.settings['WC_UPDATE_HTTP_TIMEOUT'] = '1'
            path = self.sensor.dir / 'catalogue.json'
            path.write_text(json.dumps(value))
            with self.subTest(name):
                document = self.sensor.updater().cmd_daemon(60, source=str(path), once=True)
                self.assertIn(document['state'], wc.STATES)
                self.assertNotIn(document['state'], ('downloaded', 'ready'))
        self.assertEqual(list(self.sensor.download_dir.iterdir()), [])

    def test_no_internet_is_said_in_words(self):
        # A network without a name server: the image's name lookup says "Device or resource busy".
        for cause, words in ((OSError(wc.errno.EBUSY, 'Device or resource busy'), ('cannot reach the internet', 'name server')),
                             (socket.gaierror(-3, 'Temporary failure in name resolution'), ('cannot reach the internet', 'name server')),
                             (OSError(wc.errno.ENETUNREACH, 'Network is unreachable'), ('cannot reach the internet',))):
            with mock.patch.object(wc.urllib.request, 'urlopen', side_effect=wc.urllib.error.URLError(cause)):
                document = self.sensor.updater().cmd_daemon(60, source='https://example.invalid/x.json', once=True)
            self.assertEqual(document['reason_kind'], 'catalogue_unreachable')
            self.assert_says(document['reason'], *words)

    def test_text_that_is_not_json_has_its_own_reason(self):
        for text in ('', '<html>', '{"a":', '[' * 100000, '\x00\xff'):
            path = self.sensor.dir / 'catalogue.json'
            path.write_text(text)
            document = self.sensor.updater().cmd_daemon(60, source=str(path), once=True)
            self.assertEqual(document['state'], 'failed', text[:9])
            self.assertIn(document['reason_kind'], ('catalogue_invalid', 'catalogue_unreachable'), text[:9])


class RetrySoon(Base):
    """After a restart the first check runs before name lookup works, so it is tried again soon."""

    def waits(self, sources, interval=21600):
        """The pauses the service makes when the check gets these catalogues in turn."""
        updater, pauses, sources = self.sensor.updater(), [], list(sources)
        real = wc.fetch_catalogue

        def fetch(env, _source=None):
            return real(env, sources.pop(0))

        def pause(seconds):
            pauses.append(seconds)
            return not sources
        self.sensor.settings['WC_UPDATE_AUTO_DOWNLOAD'] = 'off'
        updater.env = self.sensor.env()
        with mock.patch.object(wc, 'fetch_catalogue', fetch):
            updater.cmd_daemon(interval, pause=pause)
        return pauses

    def test_a_failed_check_is_tried_again_soon_and_then_less_often(self):
        pauses = self.waits(['/absent'] * 14)
        self.assertLessEqual(pauses[0], 60)
        self.assertEqual(pauses, sorted(pauses))
        self.assertGreater(pauses[3], pauses[0])
        self.assertEqual(pauses[-1], 21600)
        # A sensor that never sees the Internet asks about ten times, not all day.
        self.assertLess(len([p for p in pauses if p < 21600]), 12)

    def test_a_good_check_returns_to_the_normal_pace(self):
        good = catalogue_file(self.sensor)
        self.assertEqual(self.waits(['/absent', '/absent', good, '/absent'])[2:], [21600, 60])

    def test_a_refusal_that_waiting_cannot_change_is_not_hurried(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['version'] = '1.0.2'
        self.assertEqual(self.waits([catalogue_file(self.sensor, value)]), [21600])

    def test_a_shorter_setting_is_never_made_longer(self):
        self.assertEqual(self.waits(['/absent'] * 3, interval=90), [60, 90, 90])

    def test_the_service_stops_at_once_when_it_is_told_to(self):
        self.sensor.write_config()
        process = subprocess.Popen([sys.executable, str(SCRIPT), '--root', str(self.sensor.dir), '--catalogue',
                                    '/absent', 'daemon'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(process.stdout.close)
        watchdog = threading.Timer(20, process.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        for line in process.stdout:
            if b'not readable' in line:
                break
        started = time.monotonic()
        process.terminate()
        self.assertEqual(process.wait(20), 0)
        self.assertLess(time.monotonic() - started, 4)


class NewerThanPublished(Base):
    """A sensor with a version that is not published yet is not a fault and not a refusal."""

    def test_it_reads_as_up_to_date_and_says_which_versions(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['version'] = '1.0.8'
        document = self.sensor.updater().cmd_check(source=catalogue_file(self.sensor, value))
        self.assertEqual((document['state'], document['comparison']), ('up_to_date', 'newer'))
        self.assertEqual(document['reason_kind'], 'newer_than_published')
        self.assertTrue(document['catalogue']['ok'])
        self.assert_says(document['reason'], '1.0.9', '1.0.8')
        self.assert_never_says(document['reason'], 'older', 'refus', 'downgrade')

    def test_putting_the_older_version_on_is_still_refused(self):
        artifact = self.artifact()
        document = self.sensor.updater().cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.8')
        self.assertEqual((document['state'], document['reason_kind']), ('downgrade_refused', 'downgrade'))
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])


class TrialsThatDoNotStay(Base):
    """The previous version comes back by itself, and its owner is told why."""

    def pending(self, **fields):
        record = {'tier': 'image', 'artifact': 'x', 'version': '1.0.10', 'pending': True, 'tryboot_from': 'A',
                  'from_version': '1.0.9', 'baseline': {'radios': [], 'board_identified': False}}
        path = self.sensor.state_dir / 'pending-tryboot.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        wc.atomic_json(path, dict(record, **fields))
        return path

    def boot(self, active, default):
        self.sensor.stub('boot-info', message=json.dumps({'active_set': active, 'default_set': default}))

    def read(self):
        return json.loads(self.sensor.env().runtime_state.read_text())

    def returned(self, **fields):
        self.pending(**fields)
        self.boot('A', 'A')
        document = self.sensor.updater().cmd_confirm()
        self.assertEqual(document['reason_kind'], 'nothing_to_confirm')     # the service itself did not fail
        return self.read()

    def test_every_failed_check_goes_back_not_only_the_owners_software(self):
        # wlanpi-core dead on the trial: the sensor sat on the broken version until someone cut its power.
        self.boot('B', 'A')
        path = self.pending()
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.settings['WC_UPDATE_CORE_PORT'] = '9'
        self.assertEqual(self.sensor.updater().cmd_confirm()['reason_kind'], 'health_check_failed')
        words = "the sensor's own service does not answer"
        self.assertEqual(self.sensor.called('wc-userlayer'), ['verify', 'rollback ' + words])
        self.assertEqual(json.loads(path.read_text())['failed'], words)

    def test_a_dry_run_asks_for_no_restart(self):
        self.boot('B', 'A')
        before = self.pending().read_text()
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.settings['WC_UPDATE_CORE_PORT'] = '9'
        self.sensor.updater().cmd_confirm(dry_run=True)
        self.assertEqual(self.sensor.called('wc-userlayer'), ['verify'])
        self.assertEqual((self.sensor.state_dir / 'pending-tryboot.json').read_text(), before)

    def test_a_commit_that_fails_goes_back_too(self):
        self.boot('B', 'A')
        path = self.pending()
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.sensor.stub('commit-current-partition', code=1, message='wc-ab: Pi boot selection readback failed')
        with CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            self.assertEqual(self.sensor.updater().cmd_confirm()['reason_kind'], 'commit_failed')
        self.assertTrue(self.sensor.called('wc-userlayer')[-1].startswith('rollback the new version could not be kept'))
        self.assert_says(json.loads(path.read_text())['failed'], 'readback failed')

    def test_a_dry_run_on_an_ordinary_start_keeps_a_prepared_update(self):
        self.boot('A', 'A')
        self.sensor.stage_record(self.artifact())
        path = self.pending()
        self.sensor.updater().cmd_confirm(dry_run=True)
        self.assertTrue(path.exists())
        self.assertIsNotNone(self.sensor.updater().staged())

    def test_a_preflight_is_not_an_update_that_failed(self):
        # The apps ask `--dry-run install` first. It left the record of a trial, and the next
        # ordinary start said "The update to 1.0.10 was not kept" of one that nobody had started.
        self.boot('A', 'A')
        self.sensor.stage_record(self.artifact())
        self.assertEqual(self.sensor.updater().cmd_install(dry_run=True)['reason'], 'dry run')
        self.assertFalse((self.sensor.state_dir / 'pending-tryboot.json').exists())
        self.sensor.updater().cmd_confirm()
        self.assertEqual(self.read()['reason_kind'], 'staged_discarded')
        self.assertNotIn('last_update', self.read())

    def test_a_restart_that_was_refused_is_not_an_update_that_failed(self):
        self.boot('A', 'A')
        self.sensor.stage_record(self.artifact())
        self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: Busy: Packet capture; stop that job first')
        self.assertEqual(self.sensor.updater().cmd_install()['reason_kind'], 'jobs_running')
        self.assertIsNotNone(self.sensor.updater().staged())        # still prepared: try again after the capture
        self.sensor.updater().cmd_confirm()
        self.assertEqual(self.read()['reason_kind'], 'staged_discarded')
        self.assertNotIn('last_update', self.read())

    def test_a_preflight_says_what_would_refuse_the_restart(self):
        self.boot('A', 'A')
        self.sensor.stage_record(self.artifact())
        self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: Busy: Packet capture; stop that job first')
        document = self.sensor.updater().cmd_install(dry_run=True)
        self.assertEqual((document['state'], document['reason_kind']), ('ready', 'jobs_running'))
        self.assert_says(document['reason'], 'Packet capture')

    def test_the_owner_is_told_what_failed(self):
        document = self.returned(trial_started=1, failed='the touchscreen does not start')
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'trial_returned'))
        self.assert_says(document['reason'], '1.0.10', '1.0.9', 'the touchscreen does not start')

    def test_the_owner_is_told_about_a_cut_and_about_a_version_that_never_started(self):
        self.assert_says(self.returned(trial_started=1)['reason'], 'lost power')
        self.assert_says(self.returned()['reason'], 'did not start')

    def test_it_is_still_told_after_the_next_check_and_the_next_start(self):
        self.returned(failed='x')
        updater = self.sensor.updater()
        self.assertEqual(updater.cmd_check(source=catalogue_file(self.sensor))['last_update']['version'], '1.0.10')
        updater.cmd_confirm()                                       # the next ordinary start
        self.sensor.env().runtime_state.unlink()                    # /run is empty then
        self.assertEqual(self.sensor.updater().status()['last_update']['version'], '1.0.10')

    def test_preparing_the_next_update_ends_the_message(self):
        self.returned(failed='x')
        artifact = self.artifact()
        document = self.sensor.updater().cmd_stage(artifact=artifact, sha256=wc.sha256_file(artifact), version='1.0.10')
        self.assertEqual(document['state'], 'ready')
        self.assertNotIn('last_update', document)

    def test_power_lost_between_the_commit_and_its_clean_up(self):
        self.pending()
        self.boot('B', 'B')
        self.sensor.stub('wc-userlayer', message='')
        self.sensor.updater().cmd_confirm()
        self.assertEqual(wc.install_floor(self.sensor.env()), '1.0.10')
        self.assertEqual(self.sensor.called('wc-userlayer'), ['finish'])
        self.assertFalse((self.sensor.state_dir / 'last-update.json').exists())
        self.assertFalse((self.sensor.state_dir / 'pending-tryboot.json').exists())

    def test_a_hand_back_is_not_reported_as_an_update_that_did_not_stay(self):
        self.boot('B', 'A')
        path = self.pending(artifact='/x', sha256='a' * 64)
        self.sensor.stub('wc-userlayer', message='{"state": "handing_back", "message": "Restarting"}')
        self.sensor.updater().cmd_confirm()
        self.assertTrue(json.loads(path.read_text())['handed_back'])
        self.boot('A', 'A')
        self.sensor.updater().cmd_confirm()
        self.assertFalse((self.sensor.state_dir / 'last-update.json').exists())
        self.assertNotEqual(self.read()['reason_kind'], 'trial_returned')

    def test_a_card_that_cannot_be_written_does_not_undo_a_commit(self):
        self.boot('B', 'A')
        self.pending()
        with CoreStub() as core, mock.patch.object(wc, 'raise_install_floor', side_effect=OSError(28, 'full')):
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            self.assertEqual(self.sensor.updater().cmd_confirm()['state'], 'committed')


class PreparedAgain(Base):
    def test_the_record_of_a_restart_names_the_start_that_asked_for_it(self):
        path = self.sensor.dir / 'proc/sys/kernel/random/boot_id'
        path.parent.mkdir(parents=True)
        path.write_text('this-start\n')
        self.sensor.stage_record(self.artifact())
        self.sensor.updater().cmd_install()
        self.assertEqual(json.loads((self.sensor.state_dir / 'pending-tryboot.json').read_text())['boot_id'], 'this-start')

    def test_a_restart_helper_that_ran_out_of_time_has_not_refused(self):
        self.sensor.stage_record(self.artifact())
        updater = self.sensor.updater()
        run = updater.env.run
        with mock.patch.object(updater.env, 'run', side_effect=lambda argv, **o: (124, '', 'timed out after 120 s')
                               if 'tryboot' in argv[0] else run(argv, **o)):
            document = updater.cmd_install()
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'no_restart'))
        self.assertNotIn('refused', json.loads((self.sensor.state_dir / 'pending-tryboot.json').read_text()))

    def test_another_system_than_the_one_prepared_has_its_own_kind(self):
        # The words of wc_ab.trial(); tests/test_updates_from_the_console.py holds the two together.
        for said in ('staged boot files changed', 'staged root metadata changed', 'staged update does not match this device/slot'):
            self.sensor.stage_record(self.artifact())
            self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: ' + said)
            for dry_run in (True, False):
                self.assertEqual(self.sensor.updater().cmd_install(dry_run=dry_run)['reason_kind'], 'staged_changed', said)

    def test_a_discarded_update_is_prepared_again(self):
        self.sensor.stage_record(self.artifact())
        remembered = self.sensor.state_dir / 'downloaded.json'
        remembered.write_text('{}')
        document = self.sensor.updater().cmd_discard()
        self.assertEqual((document['state'], document['reason_kind']), ('idle', 'staged_discarded'))
        self.assertIsNone(self.sensor.updater().staged())
        self.assertFalse(remembered.exists())
        self.assertTrue((self.sensor.download_dir / self.artifact().name).exists())     # it may still be good
        self.sensor.updater().cmd_discard()                                             # nothing there is no fault

    def test_a_trial_keeps_its_record(self):
        self.sensor.stage_record(self.artifact())
        self.sensor.stub('boot-info', message='{"active_set":"B","default_set":"A"}')
        self.assertEqual(self.sensor.updater().cmd_discard()['reason_kind'], 'trial_in_progress')
        self.assertIsNotNone(self.sensor.updater().staged())


class StagesThatGoWrong(Base):
    def stage(self, updater=None, version='1.0.10', name='image.img.xz'):
        artifact = self.artifact(name)
        return (updater or self.sensor.updater()).cmd_stage(
            artifact=artifact, sha256=wc.sha256_file(artifact), version=version)

    def test_a_failed_stage_takes_back_the_offer_of_the_one_before(self):
        # The slot was overwritten; the old record still said "ready to install".
        self.assertEqual(self.stage()['state'], 'ready')
        self.sensor.stub('update-alternate-partition', code=1, message='wc-ab: no space')
        self.assertEqual(self.stage(version='1.0.11')['reason_kind'], 'flash_failed')
        self.assertIsNone(self.sensor.updater().staged())
        self.assertEqual(self.sensor.updater().cmd_install()['reason_kind'], 'safety_check_failed')
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_a_full_or_read_only_card_is_a_reason_and_not_a_traceback(self):
        for number, kind in ((wc.errno.ENOSPC, 'no_space'), (wc.errno.EROFS, 'data_read_only'),
                             (wc.errno.EIO, 'io_error')):
            real = wc.atomic_json

            def refusing(path, *args, **kwargs):
                if 'data/wlan-commander' in str(path):
                    raise OSError(number, os.strerror(number))
                return real(path, *args, **kwargs)
            with mock.patch.object(wc, 'atomic_json', refusing):
                document = self.stage()
            self.assertEqual((document['state'], document['reason_kind']), ('failed', kind))
            self.assertIsNone(self.sensor.updater().staged())

    def test_a_full_disk_in_the_helper_has_its_own_kind(self):
        for said, kind in (('wc-ab: the data partition has 900 MB free and preparing this update needs 2009 MB', 'no_space'),
                           ('wc-ab: [Errno 28] No space left on device', 'no_space'),
                           ("wc-ab: [Errno 30] Read-only file system: '/data/x'", 'data_read_only'),
                           ('wc-ab: Busy: Packet capture; stop that job first', 'jobs_running'),
                           ('wc-ab: update held: your file /srv/x and the new image both provide this path', 'held'),
                           ('wc-ab: signed boot tree hash mismatch', 'flash_failed')):
            self.sensor.stub('update-alternate-partition', code=1, message=said)
            self.assertEqual(self.stage()['reason_kind'], kind, said)

    def test_two_stages_at_once(self):
        updater = self.sensor.updater()
        updater.write_state('staging', tier='image', latest='1.0.10')
        with updater.only_one('update'):
            document = self.stage(self.sensor.updater())
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'busy'))
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        # The one that is running keeps its own state.
        self.assertEqual(self.sensor.updater().status()['state'], 'staging')

    def test_a_wrong_signature_is_fetched_again_and_not_kept_for_ever(self):
        self.sensor.stub('verify-artifact.sh', code=5, message='pinned key did not verify')
        self.assertEqual(self.stage()['reason_kind'], 'signature_invalid')
        self.assertFalse((self.sensor.download_dir / 'image.img.xz.sig').exists())
        self.assertTrue((self.sensor.download_dir / 'image.img.xz').exists())

    def test_the_records_the_next_start_needs_are_on_the_card(self):
        synced = []
        real = os.fsync
        with mock.patch.object(wc.os, 'fsync', side_effect=lambda fd: (synced.append(os.fstat(fd).st_mode), real(fd))):
            self.stage()
            files = len(synced)
            self.sensor.updater().cmd_install()
        self.assertGreaterEqual(files, 2)
        self.assertGreaterEqual(len(synced) - files, 2)


class OldDownloads(Base):
    """/data/updates grew by 1 GB a release until a small card could not update."""

    def files(self, *names, age=7200):
        for name in names:
            path = self.sensor.download_dir / name
            path.write_bytes(b'x')
            os.utime(path, (time.time() - age,) * 2)

    def left(self):
        return sorted(p.name for p in self.sensor.download_dir.iterdir())

    def ota(self, version, end=''):
        return 'wlan-commander-sensor-%s-ota.img.xz%s' % (version, end)

    def setUp(self):
        super().setUp()
        running = wc.installed_image(self.sensor.env())['version']
        major, minor, patch = (int(n) for n in running.split('.'))
        self.old = '%d.%d.%d' % (major, minor, patch - 1)
        self.running = running
        self.new, self.newer = ('%d.%d.%d' % (major, minor, patch + n) for n in (1, 2))

    def test_a_cycle_removes_what_is_not_newer_than_the_running_version(self):
        self.files(self.ota(self.old), self.ota(self.old, '.sig'), self.ota(self.old, '.p7'),
                   self.ota(self.old, '.part'), self.ota(self.old, '.wcpart'), self.ota(self.running),
                   'wlan-commander-sensor-%s-kernelbridge7-arm64.deb' % self.old,
                   self.ota(self.new), self.ota(self.new, '.sig'))
        self.sensor.updater().cmd_daemon(
            60, source=str(self.sensor.dir / 'absent.json'), once=True)
        self.assertEqual(self.left(), [self.ota(self.new), self.ota(self.new, '.sig')])

    def test_a_download_that_was_never_installed_goes_when_a_newer_one_is_fetched(self):
        self.files(self.ota(self.new), self.ota(self.newer))
        self.sensor.updater().clear_old_downloads(latest=self.newer)
        self.assertEqual(self.left(), [self.ota(self.newer)])

    def test_files_that_are_not_ours_stay(self):
        mine = ['install.log', 'notes-2.1.1.img.xz', 'my-wlan-commander-sensor-0.0.1-ota.img.xz',
                'wlan-commander-sensor-0.0.1-ota.img.xz.bak']
        self.files(*mine)
        self.sensor.updater().clear_old_downloads(latest=self.newer)
        self.assertEqual(self.left(), sorted(mine))

    def test_a_file_still_being_sent_stays(self):
        self.files(self.ota(self.old), age=60)
        self.assertEqual(self.sensor.updater().clear_old_downloads(), [])
        self.assertEqual(self.left(), [self.ota(self.old)])

    def test_the_staged_file_stays(self):
        self.files(self.ota(self.old), self.ota(self.old, '.sig'))
        self.sensor.stage_record(self.sensor.download_dir / self.ota(self.old))
        self.assertEqual(self.sensor.updater().clear_old_downloads(), [])

    def test_what_an_interrupted_stage_left_is_removed_without_another_update(self):
        # What a power cut in the middle of a stage leaves behind.
        updater = self.sensor.updater()
        updater.clear_old_downloads()
        self.assertEqual(self.sensor.called('update-alternate-partition'), [])
        (self.sensor.dir / 'data/wlan-commander/.ota-x').mkdir(parents=True)
        updater.clear_old_downloads()
        self.assertEqual(self.sensor.called('update-alternate-partition'), ['--clean'])

    def test_nothing_goes_during_a_trial_boot_or_a_stage(self):
        self.files(self.ota(self.old))
        updater = self.sensor.updater()
        updater.pending_file.parent.mkdir(parents=True, exist_ok=True)
        updater.pending_file.write_text('{}')
        self.assertEqual(updater.clear_old_downloads(), [])
        updater.pending_file.unlink()
        with updater.only_one('update'):
            updater.write_state('staging')
            self.assertEqual(updater.clear_old_downloads(), [])
        self.assertEqual(self.left(), [self.ota(self.old)])


class InstallOutranksCheck(Base):
    """The background catalogue check never reports over an install transaction."""

    UNREACHABLE = 'http://127.0.0.1:9/catalogue.json'

    def status_json(self, *argv):
        from io import StringIO
        out, sys.stdout = sys.stdout, StringIO()
        try:
            code = wc.main(['--root', str(self.sensor.dir), '--json'] + list(argv))
            return code, json.loads(sys.stdout.getvalue())
        finally:
            sys.stdout = out

    def test_the_nanopi_trial_reads_confirming_with_no_internet(self):
        # While `confirming`, a check without internet must not turn a healthy update into a failed one.
        self.sensor.write_config()
        updater = self.sensor.updater()
        updater.write_state('confirming', tier='image', latest='2.1.36')
        updater.cmd_daemon(60, source=self.UNREACHABLE, once=True)
        code, document = self.status_json('status')
        self.assertEqual((code, document['state'], document['reason_kind']), (0, 'confirming', None))
        self.assertEqual(document['catalogue']['ok'], False)
        self.assertEqual(document['catalogue']['reason_kind'], 'catalogue_unreachable')

    def test_every_install_state_holds_against_a_failed_check(self):
        for state, fields in (('verifying', {}), ('staging', {}), ('ready', {}), ('confirming', {}), ('committed', {}),
                              ('installing', {'reason_kind': 'keeping_apps', 'reason': 'Restarting to keep your apps'}),
                              ('failed', {'reason_kind': 'health_check_failed', 'reason': 'health checks failed'})):
            updater = self.sensor.updater()
            with updater.only_one('update'):
                updater.write_state(state, tier='image', **fields)
                document = updater.cmd_check(source=self.UNREACHABLE)
            self.assertEqual((document['state'], document['reason_kind']), (state, fields.get('reason_kind')), state)
            self.assertEqual(document['catalogue']['reason_kind'], 'catalogue_unreachable', state)

    def test_with_no_install_the_check_failure_is_still_the_state(self):
        document = self.sensor.updater().cmd_check(source=self.UNREACHABLE)
        self.assertEqual((document['state'], document['reason_kind']), ('failed', 'catalogue_unreachable'))
        self.assertEqual((document['origin'], document['catalogue']['ok']), ('check', False))

    def test_a_good_check_never_ends_a_running_install_but_follows_a_finished_one(self):
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['version'] = '1.0.9'
        updater = self.sensor.updater()
        updater.write_state('confirming', tier='image')
        document = updater.cmd_check(source=catalogue_file(self.sensor, value))
        self.assertEqual(document['state'], 'confirming')
        self.assertEqual((document['catalogue']['ok'], document['catalogue']['state']), (True, 'up_to_date'))
        updater.write_state('committed', tier='image')
        self.assertEqual(updater.cmd_check(source=catalogue_file(self.sensor, value))['state'], 'up_to_date')

    def test_the_check_beside_an_install_exits_non_zero_for_itself(self):
        self.sensor.write_config()
        self.sensor.updater().write_state('confirming', tier='image')
        code, document = self.status_json('--catalogue', self.UNREACHABLE, 'check')
        self.assertEqual((code, document['state']), (1, 'confirming'))

    def test_an_install_whose_writer_died_stops_holding(self):
        updater = self.sensor.updater()
        document = updater.write_state('confirming', tier='image')
        document['updated_uptime_ms'] -= wc.TRANSACTION_HOLD_MS + 1000
        wc.atomic_json(self.sensor.env().runtime_state, document)
        self.assertEqual(updater.cmd_check(source=self.UNREACHABLE)['state'], 'failed')

    def test_a_preparation_that_was_killed_holds_nothing_back(self):
        # Its lock went with it. The state stayed, and every new try waited three hours for it.
        updater = self.sensor.updater()
        for state in ('verifying', 'staging'):
            updater.write_state(state, tier='image', latest='1.0.10')
            self.assertEqual(updater.cmd_check(source=catalogue_file(self.sensor))['state'], 'update_available', state)
            with updater.only_one('update'):
                updater.write_state(state, tier='image', latest='1.0.10')
                self.assertEqual(updater.cmd_check(source=catalogue_file(self.sensor))['state'], state)

    def test_a_clock_that_is_set_during_an_install_does_not_end_it(self):
        updater = self.sensor.updater()
        for hours in (-9000, 9000):
            updater.write_state('confirming', tier='image')
            now = time.time() + hours * 3600
            with mock.patch.object(wc.time, 'time', return_value=now):
                document = updater.cmd_check(source=catalogue_file(self.sensor))
            self.assertEqual(document['state'], 'confirming', hours)

    def test_a_download_without_internet_is_a_reason_and_not_a_traceback(self):
        self.sensor.write_config()
        code, document = self.status_json('--catalogue', self.UNREACHABLE, 'download')
        self.assertEqual((code, document['state'], document['reason_kind']), (1, 'failed', 'catalogue_unreachable'))

    def test_no_download_beside_an_install(self):
        body = b'z' * 12
        with Serving(body) as server:
            value = json.loads(json.dumps(CATALOGUE))
            value['wlanpi-go']['download_url'] = server.url
            value['wlanpi-go']['sig_url'] = server.url
            value['wlanpi-go']['sha256'] = wc.hashlib.sha256(body).hexdigest()
            updater = self.sensor.updater()
            with updater.only_one('update'):
                updater.write_state('staging', tier='image')
                document = updater.cmd_daemon(60, source=catalogue_file(self.sensor, value), once=True)
        self.assertEqual(document['state'], 'staging')
        self.assertEqual(document['catalogue']['state'], 'update_available')
        self.assertEqual(list(self.sensor.download_dir.glob('*')), [])

    def test_the_last_check_result_survives_the_install_writes(self):
        updater = self.sensor.updater()
        updater.write_state('confirming', tier='image')
        updater.cmd_check(source=self.UNREACHABLE)
        document = updater.write_state('committed', tier='image')
        self.assertEqual((document['origin'], document['catalogue']['ok']), ('install', False))

class CommandLine(Base):
    def run_main(self, *argv):
        from io import StringIO
        out, sys.stdout = sys.stdout, StringIO()
        try:
            code = wc.main(['--root', str(self.sensor.dir)] + list(argv))
            return code, sys.stdout.getvalue()
        finally:
            sys.stdout = out

    def test_status_json_is_parseable_on_a_fresh_device(self):
        self.sensor.write_config()
        code, output = self.run_main('--json', 'status')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['schema'], wc.SCHEMA)

    def test_no_subcommand_is_status(self):
        self.sensor.write_config()
        code, output = self.run_main('--json')
        self.assertEqual(code, 0)
        self.assertIn('state', json.loads(output))

    def test_a_failure_exits_non_zero(self):
        self.sensor.write_config()
        code, _ = self.run_main('--json', '--catalogue',
                                str(self.sensor.dir / 'absent.json'), 'check')
        self.assertEqual(code, 1)

    def test_a_check_finding_nothing_new_still_exits_zero(self):
        self.sensor.write_config()
        value = json.loads(json.dumps(CATALOGUE))
        value['wlanpi-go']['version'] = '1.0.9'
        code, output = self.run_main('--json', '--catalogue',
                                     catalogue_file(self.sensor, value), 'check')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['state'], 'up_to_date')


class TouchHealth(Base):
    def panel(self):
        self.sensor.settings['WC_UPDATE_PANEL_HEALTH_WAIT']='0'
        def write(name,text):
            path=self.sensor.dir/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
        write('usr/local/lib/wc-unified/wc_display.py','# installed panel runtime\n')
        write('data/settings/display.json',json.dumps({'enabled':True,'orientation':180}))
        write('run/wc-board/board','raspberry-pi-5\n')
        write('proc/sys/kernel/random/boot_id','new-boot\n')
        return write
    def check_panel(self):
        with mock.patch.object(wc,'core_responding',return_value=(True,'OK')):
            return {name:ok for name,ok,_ in wc.health_checks(self.sensor.env(),{})}
    def test_failed_panel_or_previous_boot_marker_prevents_commit(self):
        write=self.panel()
        self.assertFalse(self.check_panel()['local touch console ready'])
        write('run/wc-display/state.json',json.dumps({'ready':True,'orientation':180}))
        write('run/wc-kiosk/ready','previous-boot\n')
        self.assertFalse(self.check_panel()['local touch console ready'])
        write('run/wc-kiosk/ready','new-boot\n')
        self.assertTrue(self.check_panel()['local touch console ready'])
    def test_older_compatible_image_recovers_headlessly(self):
        self.panel();(self.sensor.dir/'usr/local/lib/wc-unified/wc_display.py').unlink()
        self.assertNotIn('local touch console ready',self.check_panel())


class AtomicJsonConcurrency(unittest.TestCase):
    def test_simultaneous_status_writers_publish_whole_documents(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'update.json'
            barrier = threading.Barrier(8)
            replace = os.replace

            def simultaneous_replace(source, destination):
                if Path(destination) == path:
                    barrier.wait(timeout=10)
                return replace(source, destination)

            with mock.patch.object(wc.os, 'replace', side_effect=simultaneous_replace):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    writes = [pool.submit(wc.atomic_json, path,
                              {'writer': n, 'payload': str(n) * 4096}, 0o600)
                              for n in range(8)]
                    errors = [str(f.exception()) for f in writes if f.exception()]
            self.assertEqual(errors, [])
            value = json.loads(path.read_text())
            self.assertEqual(value['payload'], str(value['writer']) * 4096)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(temp).iterdir()), [path])

    def test_failed_serialization_retains_old_document_and_removes_temporary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'update.json'
            path.write_text('{"previous":true}\n')
            with mock.patch.object(wc.json, 'dump', side_effect=TypeError('fixture')):
                with self.assertRaises(TypeError):
                    wc.atomic_json(path, {'next': True})
            self.assertEqual(json.loads(path.read_text()), {'previous': True})
            self.assertEqual(list(Path(temp).iterdir()), [path])

    def test_update_json_writes_line_without_spaces_for_phone_apps(self):
        # whole-check 4.5: phone apps up to 27.1 read `"line":"stable"` / `"line":"beta"`
        # from update.json with a pattern that expects no spaces around `:`.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'update.json'
            for line in ('stable', 'beta'):
                wc.atomic_json(path, {'state': 'idle', 'line': line})
                self.assertIn(f'"line":"{line}"', path.read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)

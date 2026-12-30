#!/usr/bin/env python3
"""The image ends SSH sessions whose client vanished, idle (ClientAlive) or streaming (tcp_retries2)."""
import pathlib, re, unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
CONF = REPO / 'userpatches/overlay/etc/ssh/sshd_config.d/20-wc-clientalive.conf'
INSTALLER = REPO / 'packaging/unified/install-runtime.py'
SYSCTL = REPO / 'userpatches/overlay/etc/sysctl.d/60-wc-dead-peer.conf'


class ClientAlive(unittest.TestCase):
    def settings(self):
        lines = [l.split('#', 1)[0].strip() for l in CONF.read_text().splitlines()]
        return dict(l.split(None, 1) for l in lines if l)

    def test_dead_clients_are_reaped_within_about_a_minute(self):
        s = self.settings()
        interval, count = int(s['ClientAliveInterval']), int(s['ClientAliveCountMax'])
        self.assertGreater(interval, 0, 'ClientAliveInterval 0 never probes, so dead sessions live until TCP gives up')
        self.assertLessEqual(interval * count, 120)
        self.assertGreaterEqual(interval * count, 30, 'too aggressive for slow links such as Bluetooth PAN')

    def test_only_known_directives(self):
        self.assertEqual(set(self.settings()), {'ClientAliveInterval', 'ClientAliveCountMax'})

    def test_the_runtime_installer_ships_it(self):
        src = INSTALLER.read_text()
        self.assertRegex(src, re.escape("put(overlay / 'etc/ssh/sshd_config.d/20-wc-clientalive.conf', "
                                        "'/etc/ssh/sshd_config.d/20-wc-clientalive.conf', 0o644)"))



class SignIn(unittest.TestCase):
    """root needs a key, and the sensor answers to one name service. sshd takes the first value it reads,
    and Debian's sshd_config includes the folder before its own PermitRootLogin."""
    LOGIN = CONF.with_name('30-wc-login.conf')
    NAMES = REPO / 'userpatches/overlay/etc/systemd/resolved.conf.d/10-wc-names.conf'

    @staticmethod
    def lines(path):
        return [line for line in path.read_text().splitlines() if line and not line.startswith('#')]

    def test_the_settings(self):
        self.assertEqual(self.lines(self.LOGIN), ['PermitRootLogin prohibit-password', 'X11Forwarding no'])
        self.assertEqual(self.lines(self.NAMES), ['[Resolve]', 'LLMNR=no'])

    def test_the_runtime_installer_ships_them(self):
        source = INSTALLER.read_text()
        for name in ('etc/ssh/sshd_config.d/30-wc-login.conf', 'etc/systemd/resolved.conf.d/10-wc-names.conf'):
            self.assertIn(repr(name), source)


class DeadPeer(unittest.TestCase):
    def test_streaming_sessions_to_a_vanished_peer_end_within_minutes(self):
        values = dict(l.split('=', 1) for l in (x.split('#', 1)[0].strip() for x in SYSCTL.read_text().splitlines()) if l)
        values = {k.strip(): v.strip() for k, v in values.items()}
        self.assertEqual(set(values), {'net.ipv4.tcp_retries2'})
        self.assertTrue(8 <= int(values['net.ipv4.tcp_retries2']) < 15, 'below 8 undercuts RFC 1122; 15 is the default that left orphans 18+ min')

    def test_the_runtime_installer_ships_it(self):
        self.assertIn("put(overlay / 'etc/sysctl.d/60-wc-dead-peer.conf', '/etc/sysctl.d/60-wc-dead-peer.conf', 0o644)", INSTALLER.read_text())


if __name__ == '__main__':
    unittest.main()

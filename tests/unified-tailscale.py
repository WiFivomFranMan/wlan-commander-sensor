#!/usr/bin/env python3
"""Opt-in lifecycle, owner settings, managed mode, credential redaction, upgrades."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
import wc_tailscale as tail
import wc_resources
REAL_EXCLUSIVE = tail.exclusive

ORIGINAL_UP = ['up', '--json', '--timeout=5s', '--accept-dns=false', '--accept-routes=false', '--ssh=false',
               '--advertise-routes=', '--advertise-exit-node=false', '--exit-node=']
SECRET = 'tskey-auth-' + 'kSECRETxyz-0123456789abcdef'


def prefs(**overrides):
    """`tailscale debug prefs` for a node the console connected with its defaults."""
    value = dict(ControlURL='https://controlplane.tailscale.com', RouteAll=False, ExitNodeID='', ExitNodeIP='',
                 ExitNodeAllowLANAccess=False, CorpDNS=False, RunSSH=False, WantRunning=True, LoggedOut=False,
                 ShieldsUp=False, AdvertiseTags=None, Hostname='', AdvertiseRoutes=None, NoSNAT=False,
                 NetfilterMode=2, AutoUpdate={'Check': True}, SomeFutureField={'x': 1})
    value.update(overrides)
    return value


class Fake:
    """Tailscale's CLI, dpkg, apt and systemd as one recorded, scriptable stand-in."""

    def __init__(self, root):
        self.root = root
        self.commands = []
        self.raw = dict(BackendState='Running', TailscaleIPs=['100.64.0.1'], Self={'DNSName': 'sensor.tail.ts.net.', 'Online': True})
        self.prefs = prefs()
        self.installed = '1.104.1'
        self.held = False
        self.active = True
        self.up_code = 0
        self.after_install = None      # called with the version just installed

    def __call__(self, *args, **kwargs):
        args = tuple(str(a) for a in args)
        self.commands.append(args)
        out, code = '', 0
        if args[1:3] == ('status', '--json'):
            out = self.raw if isinstance(self.raw, str) else json.dumps(self.raw)
        elif args[1:3] == ('debug', 'prefs'):
            out = self.prefs if isinstance(self.prefs, str) else json.dumps(self.prefs)
        elif args[1:2] == ('up',):
            code = self.up_code
            if not code:
                self.apply_up(args)
        elif args[0] == 'dpkg-query':
            if self.installed:
                out = f'{self.installed}\t{"hold" if self.held else "install"}\tinstalled'
            else:
                code = 1
        elif args[:2] == ('systemctl', 'is-active'):
            code = 0 if (self.active if args[-1] == tail.UNIT else False) else 3
        elif args[0] == 'dpkg':
            out = 'arm64\n'
        elif args[:2] == ('apt-get', 'download'):
            name = args[2].replace('=', '_') + '_arm64.deb'
            (Path(kwargs['cwd'])/name).write_text('deb')
        elif args[0] == 'dpkg-deb':
            out = 'tailscale\t' + Path(args[-1]).name.split('_')[1] + '\tarm64'
        elif args[:2] == ('apt-cache', 'policy'):
            out = 'tailscale:\n  Installed: 1.104.1\n  Candidate: 1.106.0\n'
        elif args[:2] == ('apt-cache', 'madison'):
            out = ' tailscale | 1.106.0 | https://pkgs.tailscale.com/stable/debian trixie/main arm64 Packages\n' \
                  ' tailscale | 1.104.1 | https://pkgs.tailscale.com/stable/debian trixie/main arm64 Packages\n'
        elif args[:2] == ('apt-get', 'install'):
            self.installed = Path(args[-1]).name.split('_')[1]
            if self.after_install:
                self.after_install(self.installed)
        return subprocess.CompletedProcess(args, code, out, '')

    def apply_up(self, args):
        flags = dict(a[2:].split('=', 1) for a in args if a.startswith('--') and '=' in a)
        if '--reset' in args:
            self.prefs = prefs()
        self.prefs.update(CorpDNS=flags.get('accept-dns') == 'true', RouteAll=flags.get('accept-routes') == 'true',
                          RunSSH=flags.get('ssh') == 'true', Hostname=flags.get('hostname', self.prefs['Hostname']),
                          ExitNodeIP=flags.get('exit-node', ''),
                          ExitNodeAllowLANAccess=flags.get('exit-node-allow-lan-access') == 'true',
                          AdvertiseRoutes=[r for r in flags.get('advertise-routes', '').split(',') if r] +
                          (['0.0.0.0/0', '::/0'] if flags.get('advertise-exit-node') == 'true' else []),
                          ControlURL=flags.get('login-server', self.prefs['ControlURL'] if '--reset' not in args
                                               else 'https://controlplane.tailscale.com'))
        if flags.get('advertise-tags'):
            self.prefs['AdvertiseTags'] = flags['advertise-tags'].split(',')

    def ran(self, *prefix):
        return [c for c in self.commands if c[:len(prefix)] == prefix]

    def up(self):
        ups = [c for c in self.commands if c[1:2] == ('up',)]
        return list(ups[-1][1:]) if ups else None


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ('tailscale', 'tailscaled'): (self.root/name).touch()
        self.state = self.root/'state'; self.state.mkdir(mode=0o700)
        self.cache = self.root/'archives'
        self.fake = Fake(self.root)
        self.audits = []
        self.lock = patch.object(tail, 'settings_lock', side_effect=lambda: nullcontext())
        for item in (patch.object(tail, 'ROOT', self.state), patch.object(tail, 'LEGACY', self.root/'manual'),
                     patch.object(tail, 'CLI', str(self.root/'tailscale')), patch.object(tail, 'DAEMON', str(self.root/'tailscaled')),
                     patch.object(tail, 'PACKAGE_CACHE', self.cache), patch.object(tail, 'IMAGE_RECEIPT', self.root/'build.json'),
                     patch.object(tail, 'exclusive', side_effect=lambda: nullcontext()), self.lock,
                     patch.object(tail, 'run', side_effect=self.fake), patch.object(tail.time, 'sleep'),
                     patch.object(tail.wc_integrations, 'audit', side_effect=lambda *a: self.audits.append(a))):
            item.start(); self.addCleanup(item.stop)
        (self.root/'build.json').write_text(json.dumps(dict(version='1.104.1')))

    def settings(self, **values):
        (self.state/'settings.json').write_text(json.dumps(dict(schema=1, **values)))


class Lifecycle(Base):
    def setUp(self):
        super().setUp()
        self.fake.raw = dict(BackendState='NeedsLogin', AuthURL='https://login.tailscale.com/a/secret',
                             TailscaleIPs=['100.64.0.1', 'bad IP'], Self={'DNSName': 'sensor.tail.ts.net.'},
                             Peer={'private': 'not returned'}, PrivateKey='never expose')

    def test_status_redacts_peer_and_authorization_information(self):
        value = tail.status()
        self.assertNotIn('secret', json.dumps(value))
        self.assertNotIn('never expose', json.dumps(value))
        self.assertNotIn('Peer', value)
        self.assertEqual(value['addresses'], ['100.64.0.1'])
        self.assertEqual(tail.status(True)['login_url'], self.fake.raw['AuthURL'])

    def test_authorization_url_must_be_vendor_https(self):
        for url in ('javascript:alert(1)', 'https://login.tailscale.com.evil/a', 'https://evil/a', 'http://login.tailscale.com/a', 'https://u:p@login.tailscale.com/a'):
            self.assertIsNone(tail.login_url(url))

    def test_connect_is_explicit_and_preserves_lan_routing_defaults(self):
        self.assertFalse((self.state/'enabled').exists())
        value = tail.control('connect')
        self.assertTrue(value['enabled'])
        up = self.fake.up()
        for option in ('--accept-dns=false', '--accept-routes=false', '--ssh=false', '--advertise-routes=', '--advertise-exit-node=false', '--exit-node='):
            self.assertIn(option, up)

    def test_disconnect_keeps_enrollment(self):
        tail.control('connect')
        identity = self.state/'state/tailscaled.state'; identity.write_text('node identity')
        tail.control('disconnect')
        self.assertFalse((self.state/'enabled').exists())
        self.assertEqual(identity.read_text(), 'node identity')
        self.assertFalse(any('logout' in c for c in self.fake.commands))

    def test_manual_enrollment_requires_explicit_adoption(self):
        tail.LEGACY.mkdir(); (tail.LEGACY/'tailscaled.state').write_text('existing enrollment')
        with self.assertRaises(ValueError): tail.control('connect')
        tail.control('adopt', 'commander')
        self.assertEqual((self.state/'state/tailscaled.state').read_text(), 'existing enrollment')
        self.assertEqual((tail.LEGACY/'tailscaled.state').read_text(), 'existing enrollment')

    def test_cli_failure_does_not_leak_private_output(self):
        with patch.object(tail, 'run', return_value=subprocess.CompletedProcess([], 1, 'private-key', 'auth-key')):
            with self.assertRaises(ValueError) as error: tail.checked('systemctl', 'start', tail.UNIT)
        self.assertNotIn('key', str(error.exception))


class Settings(Base):
    """Connect builds `tailscale up` from the owner's settings."""

    def test_defaults_give_exactly_the_original_command(self):
        tail.control('connect')
        self.assertEqual(self.fake.up(), ORIGINAL_UP)
        # And again once Commander has recorded what it applied.
        tail.control('connect')
        self.assertEqual(self.fake.up(), ORIGINAL_UP)

    def test_a_headscale_control_server_is_the_login_server(self):
        tail.configure(dict(control_url='https://headscale.example.net/'))
        tail.control('connect')
        up = self.fake.up()
        self.assertIn('--login-server=https://headscale.example.net', up)
        self.assertIn('--reset', up)

    def test_headscale_sign_in_pages_are_shown_but_no_other_host(self):
        tail.configure(dict(control_url='https://headscale.example.net'))
        self.fake.prefs = prefs(ControlURL='https://headscale.example.net')
        self.fake.raw = dict(BackendState='NeedsLogin', AuthURL='https://headscale.example.net/register/nodekey:abc')
        self.assertEqual(tail.status(True)['login_url'], 'https://headscale.example.net/register/nodekey:abc')
        self.fake.raw['AuthURL'] = 'https://phish.example.org/register/nodekey:abc'
        self.assertNotIn('login_url', tail.status(True))

    def test_every_setting_reaches_tailscale_up(self):
        tail.configure(dict(hostname='lab-sensor', accept_routes=True, advertise_routes=['10.20.0.0/16', '192.168.7.0/24'],
                            ssh=True, accept_dns=True, advertise_tags=['tag:sensors'], exit_node='100.64.0.9'))
        tail.control('connect')
        up = self.fake.up()
        for flag in ('--hostname=lab-sensor', '--accept-routes=true', '--advertise-routes=10.20.0.0/16,192.168.7.0/24',
                     '--ssh=true', '--accept-dns=true', '--advertise-tags=tag:sensors', '--exit-node=100.64.0.9',
                     '--exit-node-allow-lan-access=true', '--reset'):
            self.assertIn(flag, up)
        self.assertTrue(tail.status()['settings_applied'])

    def test_clearing_a_setting_resets_rather_than_failing_on_unmentioned_flags(self):
        tail.configure(dict(hostname='lab-sensor'))
        tail.control('connect')
        tail.configure(dict(hostname=''))
        tail.control('connect')
        up = self.fake.up()
        self.assertIn('--reset', up)
        self.assertFalse(any(a.startswith('--hostname') for a in up))

    def test_moving_an_enrolled_sensor_to_another_control_server_signs_in_again(self):
        tail.control('connect')
        tail.configure(dict(control_url='https://headscale.example.net'))
        tail.control('connect')
        self.assertIn('--force-reauth', self.fake.up())

    def test_invalid_values_are_refused_before_anything_runs(self):
        for bad in (dict(control_url='http://headscale.example.net'), dict(control_url='https://u:p@h.example'),
                    dict(advertise_routes=['10.0.0.1/24']), dict(advertise_routes=['0.0.0.0/0']),
                    dict(advertise_tags=['sensors']), dict(hostname='bad name'), dict(exit_node='x; reboot'),
                    dict(advertise_exit_node=True, exit_node='100.64.0.9'), dict(ssh='yes'), dict(unknown=1),
                    dict(version_policy='latest')):
            with self.assertRaises(tail.Refusal, msg=str(bad)):
                tail.configure(bad)
        self.assertFalse((self.state/'settings.json').exists())

    def test_a_pin_must_name_the_installed_version(self):
        with self.assertRaisesRegex(tail.Refusal, 'use Upgrade'):
            tail.configure(dict(version_policy='pinned:1.90.0'))
        self.assertEqual(tail.configure(dict(version_policy='pinned:1.104.1'))['version']['pinned'], '1.104.1')


class Secrets(Base):
    def test_the_auth_key_never_appears_in_status_audit_settings_or_errors(self):
        value = tail.configure(dict(control_url='https://headscale.example.net'), auth_key=SECRET)
        self.assertTrue(value['settings']['auth_key_set'])
        key = self.state/'auth-key'
        self.assertEqual(key.read_text(), SECRET)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        tail.control('connect')
        self.assertIn('--auth-key=file:' + str(key), self.fake.up())
        self.assertFalse(any(SECRET in a for c in self.fake.commands for a in c))      # never on a command line
        for shown in (json.dumps(tail.status()), json.dumps(tail.status(True)), json.dumps(self.audits),
                      (self.state/'settings.json').read_text(), (self.state/'applied.json').read_text()):
            self.assertNotIn(SECRET, shown)
        for bad in (SECRET + ' trailing', SECRET * 20):
            with self.assertRaises(tail.Refusal) as error:
                tail.configure({}, auth_key=bad)
            self.assertNotIn(SECRET[:12], str(error.exception))
        self.assertFalse(tail.configure({}, clear_auth_key=True)['settings']['auth_key_set'])
        self.assertFalse(key.exists())


class Managed(Base):
    def test_managed_mode_changes_nothing(self):
        self.settings(managed_by_owner=True)
        (self.state/'enabled').write_text('1\n')
        before = len(self.fake.commands)
        for action, mode in (('connect', None), ('disconnect', None), ('logout', None), ('adopt', 'commander')):
            with self.assertRaisesRegex(tail.Refusal, 'managed by you'):
                tail.control(action, mode)
        changing = [c for c in self.fake.commands[before:] if c[:1] == ('systemctl',) or c[1:2] in (('up',), ('down',), ('logout',))]
        self.assertEqual(changing, [])
        self.assertTrue((self.state/'enabled').exists())

    def test_status_survives_garbage(self):
        self.settings(managed_by_owner=True)
        for raw in ('{not json', '[]', json.dumps(dict(BackendState='NeedsLogin', TailscaleIPs=['100.64.0.7'], Self=['x'])),
                    json.dumps(dict(BackendState=7)), json.dumps(dict(BackendState='Running', TailscaleIPs='100.64.0.7'))):
            self.fake.raw = raw
            self.fake.prefs = '<html>'
            value = tail.status(True)
            self.assertTrue(value['managed_by_owner'], raw)
            self.assertEqual(value['state'], 'unavailable', raw)
            self.assertEqual((value['addresses'], value['dns_name'], value['control_url']), ([], None, None), raw)

    def test_unknown_fields_and_states_are_tolerated(self):
        self.fake.raw = dict(BackendState='SomethingNew', NewTopLevel={'a': [1]}, TailscaleIPs=['100.64.0.1'],
                             Self={'DNSName': 'n.example.', 'Capabilities': ['x']})
        value = tail.status()
        self.assertEqual(value['state'], 'unavailable')
        self.assertEqual(value['addresses'], ['100.64.0.1'])
        self.assertEqual(value['control_url'], tail.DEFAULT_CONTROL)


class Adoption(Base):
    """An enrollment made by hand: keep managing it, or let Commander manage it."""

    def setUp(self):
        super().setUp()
        (self.state/'enabled').write_text('1\n')
        (self.state/'state').mkdir(mode=0o700); (self.state/'state/tailscaled.state').write_text('node')
        self.fake.prefs = prefs(ControlURL='https://headscale.example.net', Hostname='bench-7', RouteAll=True,
                                AdvertiseRoutes=['10.9.0.0/24'], AdvertiseTags=['tag:lab'])

    def test_a_hand_made_enrollment_is_never_overwritten_by_connect(self):
        self.assertEqual(tail.status()['adoption']['reason'], 'foreign_prefs')
        with self.assertRaisesRegex(tail.Refusal, 'set up outside the console'):
            tail.control('connect')
        self.assertIsNone(self.fake.up())

    def test_keep_managing_it_yourself_changes_nothing(self):
        before = len(self.fake.commands)
        value = tail.control('adopt', 'manage_myself')
        self.assertTrue(value['managed_by_owner'])
        self.assertIsNone(value['adoption'])
        self.assertEqual([c for c in self.fake.commands[before:] if c[:1] == ('systemctl',) or c[1:2] == ('up',)], [])

    def test_let_commander_manage_it_imports_its_settings(self):
        value = tail.control('adopt', 'commander')
        settings = value['settings']
        self.assertEqual((settings['control_url'], settings['hostname'], settings['accept_routes'],
                          settings['advertise_routes'], settings['advertise_tags']),
                         ('https://headscale.example.net', 'bench-7', True, ['10.9.0.0/24'], ['tag:lab']))
        self.assertIsNone(value['adoption'])
        self.assertTrue(value['settings_applied'])
        tail.control('connect')
        self.assertIn('--login-server=https://headscale.example.net', self.fake.up())
        self.assertNotIn('--force-reauth', self.fake.up())

    def test_options_the_console_cannot_represent_are_not_imported(self):
        self.fake.prefs['ShieldsUp'] = True
        with self.assertRaisesRegex(tail.Refusal, 'shields-up'):
            tail.control('adopt', 'commander')
        self.assertFalse((self.state/'settings.json').exists())


class Upgrade(Base):
    def setUp(self):
        super().setUp()
        self.settings(version_policy='vendor-latest')
        self.fake.prefs = prefs(ControlURL='https://headscale.example.net')
        import wc_userlayer
        for item in (patch.object(wc_userlayer, 'DEBS', self.root/'user-debs'),
                     patch.object(wc_userlayer, 'matches_installed', side_effect=lambda deb, p, v, a, root=None: v in deb.name)):
            item.start(); self.addCleanup(item.stop)

    def test_image_policy_and_holds_refuse(self):
        self.settings(version_policy='image')
        with self.assertRaisesRegex(tail.Refusal, 'image version'):
            tail.upgrade()
        self.settings(version_policy='vendor-latest')
        self.fake.held = True
        with patch.object(tail.os, 'geteuid', return_value=0), patch.object(tail.os.path, 'ismount', return_value=True):
            with self.assertRaisesRegex(tail.Refusal, 'held'):
                tail.upgrade()

    def test_a_healthy_upgrade_is_kept(self):
        result = tail.upgrade_job(wait=0)
        self.assertEqual((result['state'], result['version']), ('upgraded', '1.106.0'))
        self.assertEqual(self.fake.installed, '1.106.0')
        self.assertTrue((self.cache/'tailscale_1.104.1_arm64.deb').is_file())    # kept to go back to
        self.assertEqual(json.loads((self.state/'upgrade.json').read_text())['state'], 'upgraded')

    def test_a_failed_health_check_reinstalls_the_previous_deb(self):
        def broken(version):
            # The new daemon comes back on Tailscale's own control server.
            self.fake.prefs = prefs() if version == '1.106.0' else prefs(ControlURL='https://headscale.example.net')
        self.fake.after_install = broken
        result = tail.upgrade_job(wait=0)
        self.assertEqual(result['state'], 'reverted')
        self.assertEqual(self.fake.installed, '1.104.1')
        installs = [Path(c[-1]).name for c in self.fake.ran('apt-get', 'install')]
        self.assertEqual(installs, ['tailscale_1.106.0_arm64.deb', 'tailscale_1.104.1_arm64.deb'])
        self.assertIn('control server', result['error'])
        self.assertEqual(json.loads(tail.progress_path().read_text())['state'], 'reverted')

    def test_no_copy_of_the_installed_version_means_no_upgrade(self):
        with patch.object(self.fake, 'installed', '1.104.1'):
            original = self.fake.__class__.__call__
            def no_download(fake, *args, **kwargs):
                if args[:2] == ('apt-get', 'download') and '1.104.1' in args[2]:
                    return subprocess.CompletedProcess(args, 100, '', '')
                return original(fake, *args, **kwargs)
            with patch.object(tail, 'run', side_effect=lambda *a, **k: no_download(self.fake, *a, **k)):
                result = tail.upgrade_job(wait=0)
        self.assertEqual(result['state'], 'failed')
        self.assertIn('nothing to go back to', result['error'])
        self.assertEqual(self.fake.ran('apt-get', 'install'), [])

    def test_a_pin_follows_the_version_installed(self):
        self.settings(version_policy='pinned:1.104.1')
        result = tail.upgrade_job('1.106.0', wait=0)
        self.assertEqual(result['state'], 'upgraded')
        self.assertEqual(tail.read_settings()[0]['version_policy'], 'pinned:1.106.0')


class UpdateHealth(Base):
    def test_baseline_and_health_compare_the_control_server(self):
        self.fake.prefs = prefs(ControlURL='https://headscale.example.net')
        before = tail.baseline()
        self.assertEqual((before['enrolled'], before['control_url']), (True, 'https://headscale.example.net'))
        self.assertTrue(tail.health(before['control_url'], wait=0)[0][1])
        self.fake.prefs = prefs()
        self.assertFalse(tail.health(before['control_url'], wait=0)[0][1])
        self.fake.prefs = prefs(ControlURL='https://headscale.example.net')
        self.fake.raw = dict(BackendState='NeedsLogin')
        self.assertFalse(tail.health(before['control_url'], wait=0)[0][1])

    def test_a_signed_out_sensor_is_not_enrolled(self):
        self.fake.raw = dict(BackendState='NeedsLogin')
        self.assertFalse(tail.baseline()['enrolled'])
        self.fake.active = False
        self.assertFalse(tail.baseline()['enrolled'])




def state_file(shape):
    """tailscaled.state as Tailscale 1.104.1 writes it:
    a JSON object of base64 values. Keys below are fakes; the structure is the daemon's."""
    import base64
    b = lambda value: base64.b64encode(value if isinstance(value, bytes) else json.dumps(value).encode()).decode()
    machine = {'_machinekey': b(b'privkey:' + b'0' * 64)}
    if shape == 'fresh':
        return {}
    if shape == 'pending':                                   # `up` with a sign-in link never completed
        return machine
    profile = {'ID': '34d4', 'Name': 'lab', 'Key': 'profile-34d4', 'NodeID': '1', 'ControlURL': 'https://headscale.example.net',
               'UserProfile': {'ID': 1, 'LoginName': 'lab', 'DisplayName': 'lab'}}
    prefs = {'ControlURL': 'https://headscale.example.net', 'WantRunning': shape != 'down', 'LoggedOut': False,
             'Config': {'PrivateNodeKey': 'privkey:' + '1' * 64, 'NodeID': '1'}}
    if shape == 'logged_out':                                # `tailscale logout`: the profile and its prefs go
        return {**machine, '_current-profile': b(b'profile-34d4'), '_profiles': b({})}
    return {**machine, '_current-profile': b(b'profile-34d4'), '_profiles': b({'34d4': profile}), 'profile-34d4': b(prefs)}


class Enrollment(Base):
    """`enrolled` means the node has a login: what Sign out acts on.

    Not enrolled is a sign-in link that was never used, also after disconnect and logout,
    although the state file outlives a logout."""

    def write_state(self, shape):
        (self.state/'state').mkdir(mode=0o700, exist_ok=True)
        (self.state/'state/tailscaled.state').write_text(json.dumps(state_file(shape)))

    def stopped(self):
        self.fake.raw = '{'           # the daemon is not running: the CLI cannot answer
        self.fake.prefs = '{'

    def test_a_stopped_daemon_is_read_from_its_state_file(self):
        self.stopped()
        for shape, expected in (('fresh', False), ('pending', False), ('logged_in', True), ('down', True),
                                ('logged_out', False)):
            self.write_state(shape)
            self.assertIs(tail.status()['enrolled'], expected, shape)
        (self.state/'state/tailscaled.state').unlink()
        self.assertIs(tail.status()['enrolled'], False)

    def test_the_pro_sequence_ends_signed_out(self):
        self.write_state('pending')
        self.fake.raw = dict(BackendState='NeedsLogin', AuthURL='https://login.tailscale.com/a/abc')
        self.assertIs(tail.status()['enrolled'], False)              # a pending sign-in is not a login
        self.stopped()                                               # disconnect, then logout
        self.assertIs(tail.status()['enrolled'], False)

    def test_a_running_daemon_answers_for_itself(self):
        self.write_state('logged_in')
        for backend, expected in (('Running', True), ('Stopped', True), ('NeedsMachineAuth', True), ('Starting', True),
                                  ('NeedsLogin', False)):
            self.fake.raw = dict(BackendState=backend)
            self.assertIs(tail.status()['enrolled'], expected, backend)
        # A state the CLI reports but this console does not know: the file decides.
        self.fake.raw = dict(BackendState='SomethingNew')
        self.assertIs(tail.status()['enrolled'], True)
        self.write_state('logged_out')
        self.assertIs(tail.status()['enrolled'], False)

    def test_a_state_file_in_an_unknown_format_keeps_sign_out_available(self):
        self.stopped()
        (self.state/'state').mkdir(mode=0o700, exist_ok=True)
        for text in ('not json', '[]', json.dumps({'_current-profile': '!!not base64!!', '_profiles': 'x'})):
            (self.state/'state/tailscaled.state').write_text(text)
            self.assertIs(tail.status()['enrolled'], True, text)

    def test_the_update_baseline_uses_the_same_meaning(self):
        for backend, expected in (('Running', True), ('NeedsMachineAuth', True), ('NeedsLogin', False),
                                  ('SomethingNew', False)):
            self.fake.raw = dict(BackendState=backend)
            self.assertIs(tail.baseline()['enrolled'], expected, backend)
        self.fake.raw = dict(BackendState='SomethingNew')
        self.assertFalse(tail.health(tail.DEFAULT_CONTROL, wait=0)[0][1])
        self.fake.raw = dict(BackendState='NeedsMachineAuth')
        self.assertTrue(tail.health(tail.DEFAULT_CONTROL, wait=0)[0][1])


class Broker:
    """The real wc_resources.Registry behind wc_resources.call. Only the socket's
    SO_PEERCRED and /proc are replaced, which macOS lacks: every request comes
    from this process, and only the pids in `alive` are running."""

    def __init__(self):
        self.pid = os.getpid()
        self.alive = {self.pid}
        self.registry = wc_resources.Registry(identity=lambda pid: 'started' if pid in self.alive else None,
                                              external=lambda requested: [], profile=lambda: None)

    def __call__(self, request, path=None, timeout=10):
        return json.loads(json.dumps(self.registry.dispatch(json.loads(json.dumps(request)), self.pid)))


class Lease(Base):
    """Every change holds the maintenance reservation and gives it back.

    exclusive() attaches the reservation to its own process. `release` is refused
    while that process lives, so it has to `finish`; otherwise the reservation stayed
    held, so every other tool read Busy until the portal restarted."""

    def setUp(self):
        super().setUp()
        self.broker = Broker()
        for item in (patch.object(tail, 'exclusive', REAL_EXCLUSIVE), patch.object(wc_resources, 'call', side_effect=self.broker),
                     patch.object(tail.os, 'geteuid', return_value=0), patch.object(tail.os.path, 'ismount', return_value=True),
                     patch.object(tail, 'private_directory')):
            item.start(); self.addCleanup(item.stop)

    def cli(self, *argv):
        import contextlib, io
        with patch.object(sys, 'argv', ['wc-tailscale', *argv]), contextlib.redirect_stdout(io.StringIO()):
            try:
                tail.cli(); return 0
            except SystemExit as stop:
                return stop.code

    def test_connect_disconnect_and_sign_out_give_the_reservation_back(self):
        for action in ('connect', 'disconnect', 'logout'):
            tail.control(action)
            self.assertEqual(self.broker.registry.status(), [], action)
        # Nothing is left holding maintenance: any other job can start.
        self.broker.registry.acquire(['phy0'], 'Commander capture')

    def test_the_cli_exits_zero_after_a_change(self):
        for action in ('connect', 'disconnect', 'logout'):
            self.assertEqual(self.cli(action), 0, action)

    def test_a_busy_sensor_is_refused_with_the_jobs_name(self):
        self.broker.alive.add(4242)
        token = self.broker.registry.acquire(['phy0'], 'Commander capture')['token']
        self.broker.registry.attach(token, 4242)
        self.assertEqual(self.cli('connect'), 'Tailscale: Busy: Commander capture; stop that job first')
        self.assertIsNone(self.fake.up())

    def test_a_reservation_that_cannot_be_given_back_is_reported_verbatim(self):
        def guarded(*args, **kwargs):
            # A second process guards the reservation mid-change: the broker's own
            # rule then refuses to let the owner finish it.
            if args[1:2] == ('up',):
                self.broker.alive.add(4343)
                for lease in self.broker.registry.leases.values():
                    lease['guards']['4343'] = 'started'
            return self.fake(*args, **kwargs)
        with patch.object(tail, 'run', side_effect=guarded):
            code = self.cli('connect')
        self.assertTrue(str(code).startswith('Tailscale: The Tailscale change was made, but its maintenance '
                                             'reservation could not be given back: '), code)

    def test_an_error_in_the_change_is_the_one_reported(self):
        self.settings(managed_by_owner=True)
        self.assertTrue(str(self.cli('connect')).startswith('Tailscale: Tailscale is managed by you'))
        self.assertEqual(self.broker.registry.status(), [])

class PhoneCLI(Base):
    """The phones' path: SSH as the login, `sudo -n wc-tailscale …` (phone_sudoers)."""

    def setUp(self):
        super().setUp()
        self.relay = self.root/'home'; self.relay.mkdir()
        item = patch.object(tail, 'RELAY', self.relay); item.start(); self.addCleanup(item.stop)

    def cli(self, *argv):
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['wc-tailscale', *argv]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                tail.cli(); code = 0
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def test_settings_set_from_a_relayed_file_with_the_key_beside_it(self):
        (self.relay/'ts.json').write_text(json.dumps(dict(schema=1, control_url='https://headscale.example.net',
                                                          advertise_routes=['10.9.0.0/24'])))
        key = self.relay/'ts.key'; key.write_text(SECRET + '\n'); key.chmod(0o644)
        code, out, err = self.cli('settings', 'set', '--file', str(self.relay/'ts.json'), '--auth-key-file', str(key))
        self.assertEqual(code, 0, err)
        value = json.loads(out)
        self.assertEqual((value['settings']['control_url'], value['settings']['auth_key_set']), ('https://headscale.example.net', True))
        self.assertFalse(key.exists())                                       # the source is gone
        stored = self.state/'auth-key'
        self.assertEqual((stored.read_text(), stored.stat().st_mode & 0o777), (SECRET, 0o600))
        self.assertNotIn(SECRET, out + err)
        code, out, _ = self.cli('settings', 'show')
        shown = json.loads(out)
        self.assertEqual((shown['schema'], shown['auth_key_set'], shown['advertise_routes']), (1, True, ['10.9.0.0/24']))
        self.assertNotIn(SECRET, out)

    def test_a_bad_key_is_deleted_refused_and_never_repeated(self):
        (self.relay/'ts.json').write_text('{"schema": 1}')
        key = self.relay/'ts.key'; key.write_text(SECRET + ' with spaces')
        code, out, err = self.cli('settings', 'set', '--file', str(self.relay/'ts.json'), '--auth-key-file', str(key))
        self.assertNotEqual(code, 0)
        self.assertIn('auth key', str(code))
        self.assertFalse(key.exists())
        self.assertFalse((self.state/'auth-key').exists())
        self.assertNotIn(SECRET[:12], str(code) + out + err)

    def test_files_must_be_plain_files_directly_in_the_login_home(self):
        outside = self.root/'elsewhere.json'; outside.write_text('{"schema": 1}')
        link = self.relay/'link.json'; os.symlink(outside, link)
        (self.relay/'sub').mkdir(); (self.relay/'sub/ts.json').write_text('{"schema": 1}')
        for path in (outside, link, self.relay/'sub/ts.json', self.relay/'../elsewhere.json', self.relay/'missing.json'):
            code, _, _ = self.cli('settings', 'set', '--file', str(path))
            self.assertNotEqual(code, 0, path)
        self.assertTrue(outside.exists())
        for body in ('{"control_url": "https://h.example"}', '{"schema": 2}', '[]', 'not json',
                     '{"schema": 1, "auth_key": "inline"}', '{"schema": 1, "ssh": "yes"}'):
            (self.relay/'ts.json').write_text(body)
            code, _, _ = self.cli('settings', 'set', '--file', str(self.relay/'ts.json'))
            self.assertNotEqual(code, 0, body)
        self.assertFalse((self.state/'settings.json').exists())

    def test_adopt_status_and_upgrade_status(self):
        self.settings(managed_by_owner=False)
        code, out, _ = self.cli('adopt', '--mode', 'manage_myself')
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['managed_by_owner'])
        self.fake.raw = dict(BackendState='NeedsLogin', AuthURL='https://login.tailscale.com/a/x')
        self.assertNotIn('login_url', json.loads(self.cli('status')[1]))
        self.assertEqual(json.loads(self.cli('status', '--login')[1])['login_url'], 'https://login.tailscale.com/a/x')
        self.assertEqual(self.cli('upgrade-status')[:2], (0, 'null\n'))
        for argv in (('adopt', 'manage_myself'), ('adopt', '--mode'), ('status', '--everything'), ('settings',), ('frobnicate',)):
            code, out, _ = self.cli(*argv)
            self.assertIn('usage', str(code), argv)


class Sudoers(unittest.TestCase):
    """The login may run exactly the console's Tailscale actions, and nothing else."""

    ALLOWED = ['status', 'status --login', 'baseline', 'health *', 'settings show', 'settings set --file /data/home/wlanpi/*',
               'connect', 'disconnect', 'logout', 'adopt --mode manage_myself', 'adopt --mode commander',
               'upgrade', 'upgrade --to *', 'upgrade-status']

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/unified'))
        import phone_sudoers
        self.text = phone_sudoers.FILES['etc/sudoers.d/wc-tailscale']
        self.phone_sudoers = phone_sudoers

    def test_exactly_these_commands(self):
        alias, rule = self.text.splitlines()
        self.assertEqual(rule, 'wlanpi ALL=(root) NOPASSWD: WC_TAILSCALE')
        prefix = 'Cmnd_Alias WC_TAILSCALE = '
        self.assertTrue(alias.startswith(prefix))
        commands = alias[len(prefix):].split(', ')
        self.assertEqual(commands, ['/usr/local/sbin/wc-tailscale ' + c for c in self.ALLOWED])
        self.assertFalse(any('upgrade-job' in c for c in commands))

    def test_every_allowed_command_is_a_real_subcommand(self):
        samples = {'health *': ['health', '--control-url', 'https://h.example', '--wait', '0'],
                   'settings set --file /data/home/wlanpi/*': ['settings', 'set', '--file', '/data/home/wlanpi/ts.json'],
                   'upgrade --to *': ['upgrade', '--to', '1.106.0']}
        stubs = {name: patch.object(tail, name, return_value={}) for name in
                 ('status', 'baseline', 'settings_show', 'settings_from_file', 'control', 'upgrade', 'upgrade_status')}
        stubs['health'] = patch.object(tail, 'health', return_value=[('still enrolled', True, 'ok')])
        for item in stubs.values():
            item.start(); self.addCleanup(item.stop)
        import contextlib, io
        for allowed in self.ALLOWED:
            argv = samples.get(allowed, allowed.split())
            with patch.object(sys, 'argv', ['wc-tailscale', *argv]), contextlib.redirect_stdout(io.StringIO()):
                tail.main()                                    # raises on a usage error

    def test_visudo_accepts_it(self):
        import shutil
        if not shutil.which('visudo') or 'visudo-rs' in subprocess.run(['visudo', '--version'], capture_output=True, text=True).stdout:
            self.skipTest('needs the visudo of the sensor, not sudo-rs')
        with tempfile.TemporaryDirectory() as temp:
            def write(target, value, mode):
                path = Path(temp)/target.lstrip('/'); path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value); path.chmod(mode)
            self.phone_sudoers.install(write)
            self.phone_sudoers.validate(temp, visudo=shutil.which('visudo'))

if __name__ == '__main__': unittest.main()

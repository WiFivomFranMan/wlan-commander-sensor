#!/usr/bin/env python3
"""A value from the API is checked before it becomes a command argument, a file name or a unit name.

The routes come from the application's own table, so a new one with a value in its path is asked too.
"""
import ast
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

os.environ.setdefault('WC_RUNTIME_ROOT', tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime')]
from test_api_access import EXAMPLES, routes  # noqa: E402  (sets WC_PORTAL_ASSETS)
from fastapi.testclient import TestClient  # noqa: E402
import wc_portal  # noqa: E402

UNIFIED = ROOT / 'packaging/unified'
# Not a name of anything: a folder up, an option, two words, a second command, a line break, a very long one.
BAD = ('..', '-x', 'a b', 'a;b', 'a\nb', '$(a)', 'a' * 300)
IDENTIFIER, SHA = 'a' * 32, 'b' * 64
BOARD = '00:00:5e:00:53:01'
# What each route's body needs, so that only the value in the path is wrong.
BODIES = {
    'POST /tools/{tool}/start': {'interface': 'wlan0'}, 'POST /servers/{server}/start': {'interface': 'eth0'},
    'PUT /servers/{server}/autostart': {'interface': 'eth0', 'enabled': True},
    'PUT /radius/{engine}/clients/{identifier}': {'address': '192.0.2.10', 'secret': 'long-enough'},
    'PUT /radius/{engine}/users/{identifier}': {'password': 'long-enough'},
    'PUT /radius/{engine}/settings': {}, 'PUT /radius/{engine}/config/{key}': {'content': ''},
    'POST /radius/{engine}/restart': {}, 'PUT /radius/tests/custom/{identifier}': {'yaml': 'id: a'},
    'POST /radius/sessions/{identifier}/action': {'action': 'disconnect', 'connection_token': '1'},
    'POST /c5/upgrades/{identifier}/restore': {'board': BOARD, 'confirm_board': BOARD, 'request_id': 'r', 'expected_sha256': SHA},
    'POST /device/bluetooth/{action}': {'device': 'hci0_00005E005301'},
    'POST /system/update/{step}': {},
}
# Answered with success, and right to be: a hold is only looked up in a dictionary, and a custom test may be called "-x".
HARMLESS = {('DELETE /monitoring/orb/holds/{token}', bad) for bad in BAD} | {('DELETE /radius/tests/custom/{identifier}', '-x')}


class Values(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.commands = []
        def command(args, *_rest, **_options):
            self.commands.append([str(a) for a in args])
            return Mock(returncode=1, stdout='', stderr='')
        for name in ('run', 'Popen', 'check_output', 'check_call', 'call'):
            self.enterContext(patch('subprocess.' + name, command))
        # Every module's own folder, moved below one place where nothing exists.
        for name, module in list(sys.modules.items()):
            if name.startswith('wc_'):
                for key, value in list(vars(module).items()):
                    if isinstance(value, Path) and value.parts[:2] in (('/', 'data'), ('/', 'run')):
                        self.enterContext(patch.object(module, key, self.base / str(value).lstrip('/')))
        self.enterContext(patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}))
        # The updater's own package is not on a test computer, and says so before it looks at the job.
        self.enterContext(patch.object(wc_portal.wc_c5_updater, 'listing', return_value={
            'ready': True, 'error': None, 'firmware': {'app_sha256': SHA}, 'jobs': []}))
        wc_portal.sessions.clear()
        sid, csrf = wc_portal._new_session()
        self.headers = {'Cookie': 'wc_session=' + sid, 'X-WC-CSRF': csrf, 'Origin': 'https://device.local'}
        self.client = self.enterContext(TestClient(wc_portal.app, base_url='https://device.local', raise_server_exceptions=False))

    def test_a_malformed_value_in_a_path_is_refused_and_starts_or_makes_nothing(self):
        asked = 0
        for route in routes(wc_portal.app.routes):
            path = route.path.removeprefix(wc_portal.API)
            names = re.findall(r'{(\w+)(?::path)?}', path)
            if not names or path.startswith('/tools/{tool}/{path'):       # the expert tools: unified-console.py
                continue
            for method in sorted(route.methods):
                for wrong in names:
                    for bad in BAD:
                        values = {**EXAMPLES, 'tool': 'capture', wrong: bad}
                        url = re.sub(r'{(\w+)(?::path)?}', lambda m: quote(values[m[1]], safe=''), route.path)
                        if bad == '..':
                            url = url.replace('..', '%2e%2e')             # as nginx passes it on; httpx resolves the plain one
                        with self.subTest(f'{method} {path}', wrong=wrong, value=bad[:12]):
                            self.commands.clear()
                            body = BODIES.get(f'{method} {path}')
                            response = self.client.request(method, url, headers=self.headers, json=body)
                            if (f'{method} {path}', bad) not in HARMLESS:
                                self.assertIn(response.status_code, range(400, 500), response.text[:160])
                            self.assertFalse([c for c in self.commands if any(bad in argument for argument in c)])
                            self.assertFalse([p for p in self.base.rglob('*') if bad[:40] in p.name])
                            asked += 1
        self.assertGreater(asked, 200)

    def test_the_bodies_above_are_accepted(self):
        """Otherwise a refused body would hide that the path is not looked at."""
        known = {f'{method} {route.path.removeprefix(wc_portal.API)}': route
                 for route in routes(wc_portal.app.routes) for method in route.methods}
        for name, route in known.items():
            fields = route.dependant.body_params
            if fields and '{' in name and not name.split()[1].startswith('/tools/{tool}/{path'):
                with self.subTest(name):
                    self.assertIn(name, BODIES)
                    fields[0].field_info.annotation.model_validate(BODIES[name])


class Commands(unittest.TestCase):
    def test_no_command_is_a_shell_string(self):
        """subprocess gets a list; a shell is started only with a script written here, never with a value put into it."""
        files = [*(UNIFIED / 'runtime').glob('*.py'), ROOT / 'tools/sensor-mcp/sensor_mcp.py',
                 *(p for p in (UNIFIED / 'runtime').glob('wc-*') if p.is_file() and p.read_bytes()[:40].startswith(b'#!/usr/bin') and b'python' in p.read_bytes()[:40])]
        self.assertGreater(len(files), 80)
        for path in files:
            for node in ast.walk(ast.parse(path.read_text())):
                where = f'{path.name}:{getattr(node, "lineno", 0)}'
                if isinstance(node, ast.Call):
                    called = ast.unparse(node.func)
                    self.assertNotIn(called, ('os.system', 'os.popen', 'subprocess.getoutput', 'subprocess.getstatusoutput',
                                              'asyncio.create_subprocess_shell', 'eval', 'exec'), where)
                    self.assertFalse([k for k in node.keywords if k.arg == 'shell' and ast.unparse(k.value) != 'False'], where)
                if isinstance(node, (ast.List, ast.Tuple)):
                    parts = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
                    if '-c' in parts[1:] and str(parts[0]).rsplit('/', 1)[-1] in ('sh', 'bash', 'dash'):
                        self.assertIsInstance(parts[parts.index('-c') + 1], str, where + ' builds a shell script from values')


if __name__ == '__main__':
    unittest.main()

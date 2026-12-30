#!/usr/bin/env python3
"""Who may call each API route, asked of every route the console really serves.

Every route in the application's own table is requested as every kind of caller, with the route's
work replaced by a stub. The answers must be ACCESS below, so a new route fails here until someone
has written down who may use it.

    anyone      no sign-in. The routes under /tools/, /internal/ and /setup/ check the caller themselves:
                see the last two tests here and unified-portal-auth.py
    native      also the phone app's token, not only the owner's browser
    <scope>     also an API key that has this permission and no other
    key         any API key, whatever its permissions
"""
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(root / 'packaging/unified/portal')
sys.path.insert(0, str(root / 'packaging/unified'))
sys.path.insert(0, str(root / 'packaging/unified/runtime'))
import fastapi.routing
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import wc_integrations
import wc_portal

ACCESS = '''
DELETE /auth/session: native
DELETE /c5/rf/{identifier}: native
DELETE /device/bluetooth/pairing: browser only
DELETE /device/display/calibration: browser only
DELETE /device/wifi/network: browser only
DELETE /integrations/credentials/{identifier}: browser only
DELETE /integrations/jobs/{identifier}: native key
DELETE /monitoring/orb/holds/{token}: native
DELETE /radius/certificates/{identifier}: native radius:write
DELETE /radius/inputs/{identifier}: native radius:secrets
DELETE /radius/tests/custom/{identifier}: native radius:write
DELETE /radius/{engine}/{kind}/{identifier}: native radius:write
DELETE /reports/{identifier}: native
DELETE /results/artifacts/{identifier}: native
DELETE /spectrum/session: native
DELETE /tools/{tool}/{path:path}: anyone
GET /: anyone
GET /apps: native
GET /auth/session: native
GET /c5/firmware/{kind}: native
GET /c5/rf/approval/{board}: native
GET /c5/rf: native
GET /c5/updater-serial-source: native
GET /c5/updater-source: native
GET /c5/upgrades/{identifier}/backup: native
GET /c5/upgrades: native
GET /c5: native
GET /capabilities: native health:read
GET /console: native health:read
GET /device/bluetooth: browser only
GET /device/display: browser only
GET /device/wifi: browser only
GET /events: native
GET /features: native
GET /guide/usb-setup: anyone
GET /health/history: native health:read
GET /health: native health:read
GET /integrations/audit: browser only
GET /integrations/credentials: browser only
GET /integrations/jobs/{identifier}: native key
GET /integrations/jobs: native key
GET /integrations/mqtt: browser only
GET /integrations/self: native key
GET /integrations/summary: browser only
GET /integrations/tailscale: browser only
GET /internal/metrics: anyone
GET /legacy: anyone
GET /mode: native
GET /monitoring/addon: native
GET /monitoring/orb/summary: native
GET /monitoring/orb: native
GET /openapi.json: native key
GET /radius/capabilities: native radius:read
GET /radius/certificates: native radius:read
GET /radius/exports/{identifier}: native radius:read radius:secrets
GET /radius/interfaces: native radius:read
GET /radius/metering: native radius:read
GET /radius/preferences: native radius:read
GET /radius/read/{path:path}: native radius:read
GET /radius/reports/{identifier}/frames/{frame}: native artifacts:read
GET /radius/reports/{identifier}: native radius:read
GET /radius/reports: native radius:read
GET /radius/source: native radius:read
GET /radius/system/{section}: browser only
GET /radius/tests/custom: native radius:read
GET /radius/tests: native radius:read
GET /radius/{engine}/config/{key}: browser only
GET /radius/{engine}/configuration: native radius:read
GET /radius/{engine}/logs: native radius:read
GET /radius/{engine}/settings: native radius:read
GET /radius: native radius:read
GET /reports: native
GET /results/artifacts/{identifier}: native artifacts:read
GET /results/export: native results:read
GET /results: native results:read
GET /security/certificate: browser only
GET /servers/interfaces: native
GET /servers: native
GET /setup/state: anyone
GET /setup/usb-secret: anyone
GET /spectrum/session: native
GET /spectrum: native
GET /speed/download: native
GET /storage/inspection: native
GET /system/update: native
GET /system/user-layer: native
GET /time: native health:read
GET /tools/{tool}/{path:path}: anyone
GET /tools: native
HEAD /tools/{tool}/{path:path}: anyone
PATCH /tools/{tool}/{path:path}: anyone
POST /auth/password: native
POST /auth/session: anyone
POST /auth/token: anyone
POST /c5/rf/approval: native
POST /c5/rf/{identifier}/heartbeat: native
POST /c5/rf: native
POST /c5/upgrades/{identifier}/restore: native
POST /c5/upgrades: native
POST /device/bluetooth/answer: browser only
POST /device/bluetooth/scan: browser only
POST /device/bluetooth/{action}: browser only
POST /device/wifi/back: browser only
POST /device/wifi/join: browser only
POST /device/wifi/keep: browser only
POST /device/wifi/scan: browser only
POST /diagnostics/run: native
POST /features/grants: native
POST /integrations/credentials: browser only
POST /integrations/jobs: native key
POST /integrations/tailscale/upgrade: browser only
POST /integrations/tailscale: browser only
POST /mode: native
POST /monitoring/addon/download: native
POST /monitoring/addon/remove: native
POST /monitoring/addon/upload: native
POST /monitoring/orb/holds: native
POST /monitoring/orb/link: native
POST /radius/captures: native radius:test
POST /radius/certificates/export: native radius:read radius:secrets
POST /radius/certificates/generate: native radius:write
POST /radius/certificates/import: native radius:write
POST /radius/certificates/regenerate-all: native radius:write
POST /radius/inputs: native radius:secrets
POST /radius/interfaces/{interface}/scan: browser only
POST /radius/profiles: native radius:secrets
POST /radius/reports/bundle: native radius:read
POST /radius/reports/delete: native radius:write
POST /radius/run: native radius:control
POST /radius/runs: native radius:test
POST /radius/sessions/{identifier}/action: native radius:control
POST /radius/tests/validate: native radius:test
POST /radius/users/{username}/certificate: native radius:write
POST /radius/{engine}/restart: browser only
POST /reports/speed: native
POST /results/bundle: browser only
POST /security/csr: browser only
POST /servers/{server}/start: native
POST /servers/{server}/stop: native
POST /setup/claim: anyone
POST /spectrum/session: native
POST /speed/upload: native
POST /system/update/line: browser only
POST /system/update/{step}: browser only
POST /system/user-layer/choices: native
POST /time/network: browser only
POST /time/probe: browser only
POST /time/sample: browser only
POST /tools/{tool}/start: native
POST /tools/{tool}/stop: native
POST /tools/{tool}/{path:path}: anyone
PUT /apps/cockpit: native
PUT /device/display: browser only
PUT /integrations/mqtt: browser only
PUT /integrations/tailscale/settings: browser only
PUT /monitoring/dashboards: native
PUT /monitoring/orb: native
PUT /radius/management-api: native radius:control
PUT /radius/preferences: browser only
PUT /radius/tests/custom/{identifier}: native radius:write
PUT /radius/{engine}/clients/{identifier}: native radius:write
PUT /radius/{engine}/config/{key}: browser only
PUT /radius/{engine}/settings: native radius:write
PUT /radius/{engine}/users/{identifier}: native radius:write
PUT /security/acme: browser only
PUT /security/certificate: browser only
PUT /servers/{server}/autostart: native
PUT /time/settings: browser only
PUT /tools/{tool}/{path:path}: anyone
'''
IDENTIFIER = 'a' * 32
EXAMPLES = {'identifier': IDENTIFIER, 'engine': 'freeradius', 'username': 'alice', 'path': 'stats', 'tool': 'kismet',
            'kind': 'users', 'frame': '1', 'server': 'iperf3', 'section': 'routes', 'interface': 'wlan0', 'key': 'users',
            'board': '00:00:5e:00:53:01', 'token': IDENTIFIER, 'action': 'pair', 'step': 'check'}


def routes(table):
    for route in table:
        if hasattr(route, 'original_router'):
            yield from routes(route.original_router.routes)
        elif hasattr(route, 'dependant') and getattr(route, 'methods', None):
            yield route


async def reached(**_values):
    return JSONResponse({'reached': True})


class Access(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_for_real = staticmethod(fastapi.routing.run_endpoint_function)
        cls.routes = list(routes(wc_portal.app.routes))
        # FastAPI's one call into a route's own function; everything before it is the access check.
        cls.enterClassContext(patch('fastapi.routing.run_endpoint_function', reached))
        cls.client = cls.enterClassContext(TestClient(wc_portal.app, base_url='https://device.local',
                                                      follow_redirects=False))

    def setUp(self):
        wc_portal.sessions.clear()
        wc_portal.tokens.clear()
        self.sid, self.csrf = wc_portal._new_session()
        wc_portal.tokens['phone'] = {'username': 'wlanpi', 'expires': wc_portal.time.monotonic() + 600}

    def operations(self):
        for route in self.routes:
            for method in sorted(route.methods):
                yield method, route.path, re.sub(r'{(\w+)(?::path)?}', lambda name: EXAMPLES[name[1]], route.path)

    def allowed(self, method, path, **headers):
        """Refusals come before the body is checked, so an empty request asks only about access."""
        status = self.client.request(method, path, headers=headers).status_code
        return status not in (401, 403)

    def key(self, method, path, scopes):
        principal = {'kind': 'integration', 'id': IDENTIFIER, 'name': 'key', 'scopes': list(scopes),
                     'interfaces': [], 'networks': [], 'max_seconds': 900}
        with patch.object(wc_integrations, 'authenticate', return_value=principal):
            return self.allowed(method, path, Authorization='Bearer wci_key', Origin='https://device.local')

    def observed(self):
        for method, path, example in self.operations():
            if self.allowed(method, example):
                who = ['anyone']
            else:
                who = ['native'] if self.allowed(method, example, Authorization='Bearer phone',
                                                 Origin='https://device.local') else []
                if self.key(method, example, ()):
                    who.append('key')
                else:
                    who += [scope for scope in sorted(wc_integrations.SCOPES) if self.key(method, example, [scope])]
            yield f'{method} {path.removeprefix(wc_portal.API) or "/"}: {" ".join(who) or "browser only"}'

    def test_every_route_is_open_to_exactly_the_callers_written_down(self):
        self.maxDiff = None
        self.assertEqual(sorted(self.observed()), sorted(ACCESS.strip().splitlines()))

    def test_the_published_schema_says_the_same(self):
        """GET /openapi.json and the release's reference name the sign-ins each operation takes."""
        import wc_standalone_api
        wanted, said = {}, {}
        for line in ACCESS.strip().splitlines():
            operation, _, who = line.partition(': ')
            who = set() if who == 'browser only' else set(who.split())
            wanted[operation] = [] if 'anyone' in who else (
                ['BrowserSession'] + ['NativeBearer'] * ('native' in who) + ['IntegrationBearer'] * bool(who - {'native'}))
        wanted = {name.replace(':path}', '}'): schemes for name, schemes in wanted.items()}
        wanted['GET /integrations/self'] = ['IntegrationBearer']     # its own function refuses the others
        for path, item in wc_standalone_api.openapi_document(wc_portal.app, '9.9.9')['paths'].items():
            for method, operation in item.items():
                name = f'{method.upper()} {path.removeprefix(wc_portal.API)}'
                said[name] = [scheme for entry in operation.get('security', []) for scheme in entry]
        self.maxDiff = None
        self.assertEqual(said, {name: wanted.get(name) for name in said})

    def test_the_owner_reaches_every_route_and_another_site_changes_nothing(self):
        """A page on another site can make the owner's browser send a request, with the cookie at worst."""
        open_routes = {line.removesuffix(': anyone') for line in ACCESS.splitlines() if line.endswith(': anyone')}
        cookie = 'wc_session=' + self.sid
        for method, path, example in self.operations():
            name = f'{method} {path.removeprefix(wc_portal.API)}'
            with self.subTest(name):
                self.assertTrue(self.allowed(method, example, Cookie=cookie, Origin='https://device.local',
                                             **{'X-WC-CSRF': self.csrf}))
                if method in ('GET', 'HEAD') or name in open_routes:
                    continue
                self.assertFalse(self.allowed(method, example, Cookie=cookie))
                self.assertFalse(self.allowed(method, example, Cookie=cookie, Origin='https://example.com',
                                              **{'X-WC-CSRF': self.csrf}))

    def test_expert_tools_open_only_for_a_signed_in_person(self):
        async def proxy(*_arguments):
            return JSONResponse({'reached': True})
        path, cookie = '/tools/kismet/index.html', 'wc_session=' + self.sid
        with patch('fastapi.routing.run_endpoint_function', self.run_for_real), \
             patch.object(wc_portal.wc_gateway, 'proxy', proxy):
            for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
                with self.subTest(method):
                    self.assertFalse(self.allowed(method, path, Origin='https://device.local'))
                    self.assertFalse(self.key(method, path, wc_integrations.SCOPES))
                    self.assertTrue(self.allowed(method, path, Cookie=cookie, Origin='https://device.local'))
                    if method != 'GET':
                        self.assertFalse(self.allowed(method, path, Cookie=cookie))
                        self.assertFalse(self.allowed(method, path, Cookie=cookie, Origin='https://example.com'))
            self.assertFalse(self.allowed('GET', '/internal/metrics'))

    def test_expert_sockets_open_only_for_a_signed_in_person_on_this_console(self):
        cookie = {'Cookie': 'wc_session=' + self.sid}
        async def proxy(websocket, *_arguments):
            await websocket.accept()
        with patch.object(wc_portal.wc_gateway, 'websocket_proxy', proxy):
            for headers in ({}, {'Origin': 'https://device.local'}, cookie, {**cookie, 'Origin': 'https://example.com'},
                            {**cookie, 'Origin': 'http://device.local'}, {'Authorization': 'Bearer phone'}):
                with self.subTest(headers), self.assertRaises(WebSocketDisconnect):
                    with self.client.websocket_connect('/tools/kismet/x', headers={'Host': 'device.local', **headers}):
                        pass
            with self.client.websocket_connect('/tools/kismet/x', headers={**cookie, 'Host': 'device.local',
                                                                            'Origin': 'https://device.local'}):
                pass


if __name__ == '__main__':
    if sys.argv[1:] == ['--print']:
        Access.setUpClass()
        access = Access('observed')
        access.setUp()
        print('\n'.join(access.observed()))
    else:
        unittest.main()

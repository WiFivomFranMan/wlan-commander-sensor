"""Standalone Commander API. The browser and future native clients share it.

Nginx terminates HTTPS; this process binds loopback only. Legacy wlanpi-core
routes remain available while their callers migrate to this contract.
"""
from collections import defaultdict, deque
from datetime import datetime, timezone
import hmac
import hashlib
import html
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
import asyncio

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as HTTPProblem

import wc_capabilities
import wc_diagnostics
import wc_identity
import wc_jobs
import wc_modes
import wc_resources
import wc_reports
import wc_radius
import wc_servers
import wc_spectrum
import wc_orb
import wc_console
import wc_monitoring
import wc_userlayer
import wc_results
import wc_gateway
import wc_live_spectrum
import wc_c5
import wc_rf_approval
import wc_c5_rf
import wc_c5_firmware
import wc_c5_updater
import wc_radius_config
import wc_radius_api
import wc_integrations
import wc_bluetooth
import wc_storage_inspection
import wc_updates
import wc_wifi
import wc_parts

API = '/api/v2/commander'
ASSETS = Path(os.environ.get('WC_PORTAL_ASSETS', '/usr/share/wc-portal'))
IDLE_SECONDS = 4 * 60 * 60
MAX_SESSION_SECONDS = 12 * 60 * 60
TOKEN_SECONDS = 60 * 60

RELEASE_FILE = Path('/etc/wlan-commander-release')


def release_info():
    """KEY=VALUE pairs of the image's release stamp; {} where there is none (tests, dev hosts)."""
    try:
        text = RELEASE_FILE.read_text()
    except OSError:
        return {}
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line and not line.startswith('#'))


def release_version():
    # Never a literal: the API version is the image's. It read '2.1.4' for many releases.
    return release_info().get('WC_VERSION') or 'unknown'


app = FastAPI(title='WLAN Commander device API', version=release_version(),
              docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(HTTPProblem)
async def problem_page(request, error):
    """A link or an address typed in a browser gets a page to read; every program keeps getting JSON."""
    if request.method != 'GET' or 'text/html' not in request.headers.get('accept', ''):
        return await http_exception_handler(request, error)
    title, text = ('Sign in first', 'Your sign-in has ended, or this browser has not signed in yet.') if error.status_code == 401 else (
        'Page not found', 'This sensor has no page at this address.') if error.detail == 'Not Found' else (
        'This page cannot be shown', str(error.detail))
    return HTMLResponse(f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} | WLAN Commander</title><link rel="stylesheet" href="/wc-starting/starting.css"></head>
<body><main><h1>{title}</h1><p>{html.escape(text)}</p><p><a href="/">Open the sensor console</a></p></main></body></html>''',
                        status_code=error.status_code, headers={**(error.headers or {}), 'Cache-Control': 'no-store'})


sessions = {}
tokens = {}
failures = defaultdict(deque)


def _client(request):
    # Only nginx may access this loopback listener. It always overwrites this
    # header with the actual peer address.
    return request.headers.get('x-real-ip', request.client.host if request.client else 'unknown')


def _rate_limit(request, username=''):
    now = time.monotonic()
    for old in [key for key, times in failures.items() if not times or now - times[-1] > 300]:
        del failures[old]
    # Only wlanpi can sign in: every other name shares one counter, so a list of names cannot fill the memory.
    key = (_client(request), username if username in ('wlanpi', 'setup', 'password') else 'other')
    history = failures[key]
    while history and now - history[0] > 300:
        history.popleft()
    if len(history) >= 5:
        wait = max(1, int(300 - (now - history[0])) + 1)
        minutes = -(-wait // 60)
        raise HTTPException(status_code=429, headers={'Retry-After': str(wait)}, detail=(
            f'Too many wrong attempts. Wait {minutes} minute{"" if minutes == 1 else "s"}, then try again.'))
    return key


SIGN_IN_FAILED = 'Wrong username or password. The username is wlanpi; the password is the one chosen at setup.'
SETUP_FIRST = 'This sensor is waiting to be set up. Use its one-time setup code to choose a password.'
ALREADY_SET_UP = 'This sensor is already set up. Sign in with the password chosen then.'
WRONG_CODE = 'That setup code is not right. Compare it with the sensor’s screen or WC-SETUP.TXT on its card.'


def _password_checked(password):
    # wc_identity.set_password refuses these too, but there the reason was reported as a wrong setup code.
    if password is not None and any(char in password for char in '\n\r\0:'):
        raise HTTPException(status_code=400, detail='Choose a password without a colon (:) or a line break.')


def _password_not_saved(error):
    raise HTTPException(status_code=503, detail='The sensor could not save the new password. Restart it, then try again.') from error


def _pam_auth(username, password):
    if username != 'wlanpi' or not password:
        return False
    # Debian's python3-pam package exposes the PyPAM module as ``PAM``.
    # ``pam`` is a different PyPI package and is not installed in the image.
    import PAM

    def converse(_auth, queries, _data):
        responses = []
        for _prompt, kind in queries:
            if kind == PAM.PAM_PROMPT_ECHO_OFF:
                responses.append((password, 0))
            elif kind in (PAM.PAM_TEXT_INFO, PAM.PAM_ERROR_MSG):
                responses.append(('', 0))
            else:
                return None
        return responses

    auth = PAM.pam()
    auth.start('wc-portal')
    auth.set_item(PAM.PAM_USER, username)
    auth.set_item(PAM.PAM_CONV, converse)
    try:
        auth.authenticate()
        auth.acct_mgmt()
    except PAM.error:
        return False
    return True


def _new_session(username='wlanpi'):
    sid = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    now = time.monotonic()
    sessions[sid] = {'username': username, 'csrf': csrf, 'issued': now, 'last': now}
    return sid, csrf


def _set_cookie(response, sid):
    response.set_cookie('wc_session', sid, secure=True, httponly=True,
                        samesite='strict', max_age=MAX_SESSION_SECONDS, path='/')


def _same_origin(request):
    origin = request.headers.get('origin')
    if not origin:
        return
    from urllib.parse import urlsplit
    parsed = urlsplit(origin)
    if parsed.scheme != 'https' or parsed.netloc != request.headers.get('host'):
        raise HTTPException(status_code=403, detail='Cross-origin request refused')


def _authorized(request: Request):
    now = time.monotonic()
    for key, item in list(sessions.items()):
        if now - item['last'] > IDLE_SECONDS or now - item['issued'] > MAX_SESSION_SECONDS:
            sessions.pop(key, None)
    for key, item in list(tokens.items()):
        if now > item['expires']:
            tokens.pop(key, None)
    sid = request.cookies.get('wc_session')
    item = sessions.get(sid) if sid else None
    authorization = request.headers.get('authorization', '').split(None, 1)
    bearer_token = (authorization[1] if len(authorization) == 2 and authorization[0].lower() == 'bearer' else None)
    if item and not (bearer_token or '').startswith('wci_'):
        item['last'] = now
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            _same_origin(request)
            if not hmac.compare_digest(request.headers.get('x-wc-csrf', ''), item['csrf']):
                raise HTTPException(status_code=403, detail='CSRF token required')
        return {'kind': 'browser', 'username': item['username']}
    if bearer_token is not None:
        token = bearer_token
        item = tokens.get(token)
        if item and now <= item['expires']:
            return {'kind': 'native', 'username': item['username']}
        if token.startswith('wci_'):
            principal = wc_integrations.authenticate(token)
            if principal:
                try:
                    wc_integrations.authorize_path(principal, request.method,
                                                   request.url.path.removeprefix(API))
                except PermissionError as error:
                    raise HTTPException(403, str(error)) from error
                return principal
    raise HTTPException(status_code=401, detail='Sign in required')


class Login(BaseModel):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class Claim(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(min_length=16, max_length=40)
    password: str | None = Field(default=None, min_length=8, max_length=128)


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ToolStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    interface: str = Field(min_length=1, max_length=15,
                           pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    frequency: int | None = Field(default=None, ge=2000, le=7200)


class ServerStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    interface: str = Field(min_length=1, max_length=15,
                           pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')


class ServerAutostart(ServerStart):
    enabled: bool


class SpeedResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    download_mbps: float = Field(ge=0, le=100000)
    upload_mbps: float = Field(ge=0, le=100000)


class DiagnosticRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: str = Field(pattern=r'^(ping|trace|dns)$')
    target: str = Field(min_length=1, max_length=253)


class RadiusRun(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool
    engine: str = Field(pattern=r'^(cfreeradius|freeradius)$')


class ModeChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: str
    interface: str | None = None
    ethernet: str | None = None
    tethers: list[str] | None = None
    ssid: str | None = None
    passphrase: str | None = None
    frequency: int | None = None
    serial: str | None = None
    baud: int | None = None
    dns: list[str] | None = None


@app.get(API + '/setup/state')
def setup_state():
    state = wc_identity.read_state()
    return {'setup_required': state['mode'] == 'setup'}


@app.get(API + '/setup/usb-secret')
def setup_usb_secret(request: Request):
    # Nginx overwrites both headers from the actual accepted connection. over_usb checks that the
    # address is on the cable itself, not on another network that uses the same ones.
    if request.headers.get('x-wc-ingress') != wc_identity.USB_ADDRESS or not wc_identity.over_usb(_client(request)):
        raise HTTPException(status_code=403, detail='Direct USB connection required')
    code = wc_identity.setup_code()
    if not code:
        raise HTTPException(status_code=404, detail='No pending setup')
    return {'code': code, 'certificate_sha256': wc_identity._fingerprint(
        wc_identity.DATA / 'tls/cert.pem')}


@app.post(API + '/setup/claim')
def setup_claim(body: Claim, request: Request):
    _same_origin(request)
    if wc_identity.read_state()['mode'] == 'configured':
        raise HTTPException(status_code=409, detail=ALREADY_SET_UP)
    _password_checked(body.password)
    key = _rate_limit(request, 'setup')
    # Panels show the code in groups; the groups are not part of it.
    code = ''.join(body.code.split()).replace('-', '')
    try:
        result = wc_identity.claim_with_code(code, body.password)
    except ValueError:
        if wc_identity.read_state()['mode'] == 'configured':    # another browser was first
            raise HTTPException(status_code=409, detail=ALREADY_SET_UP)
        failures[key].append(time.monotonic())
        raise HTTPException(status_code=401, detail=WRONG_CODE)
    except (OSError, subprocess.SubprocessError) as error:
        _password_not_saved(error)
    failures.pop(key, None)
    sid, csrf = _new_session()
    response = JSONResponse({'configured': True, 'initial_password': result['initial_password'],
                             'csrf': csrf, 'parts': wc_parts.on()})
    _set_cookie(response, sid)
    return response


@app.post(API + '/auth/session')
def login(body: Login, request: Request):
    _same_origin(request)
    key = _rate_limit(request, body.username)
    if wc_identity.read_state()['mode'] == 'setup':
        raise HTTPException(status_code=409, detail=SETUP_FIRST)
    if not _pam_auth(body.username, body.password):
        failures[key].append(time.monotonic())
        raise HTTPException(status_code=401, detail=SIGN_IN_FAILED)
    failures.pop(key, None)
    sid, csrf = _new_session(body.username)
    response = JSONResponse({'username': body.username, 'csrf': csrf, 'parts': wc_parts.on()})
    _set_cookie(response, sid)
    return response


@app.get(API + '/auth/session')
def session_status(request: Request, _=Depends(_authorized)):
    sid = request.cookies.get('wc_session')
    if sid not in sessions:
        raise HTTPException(status_code=401, detail='Browser session required')
    return {'username': sessions[sid]['username'], 'csrf': sessions[sid]['csrf'], 'parts': wc_parts.on()}


@app.delete(API + '/auth/session')
def logout(request: Request, _=Depends(_authorized)):
    wc_c5_rf.controller.cancel_owner(_c5_principal(request))
    wc_bluetooth.cancel_owner(_bluetooth_key(request))
    sessions.pop(request.cookies.get('wc_session'), None)
    response = JSONResponse({'signed_out': True})
    response.delete_cookie('wc_session', path='/')
    return response


@app.post(API + '/auth/token')
def native_token(body: Login, request: Request):
    _same_origin(request)
    key = _rate_limit(request, body.username)
    if wc_identity.read_state()['mode'] == 'setup':
        raise HTTPException(status_code=409, detail=SETUP_FIRST)
    if not _pam_auth(body.username, body.password):
        failures[key].append(time.monotonic())
        raise HTTPException(status_code=401, detail=SIGN_IN_FAILED)
    failures.pop(key, None)
    token = secrets.token_urlsafe(32)
    tokens[token] = {'username': body.username, 'expires': time.monotonic() + TOKEN_SECONDS}
    return {'access_token': token, 'token_type': 'bearer', 'expires_in': TOKEN_SECONDS}


@app.post(API + '/auth/password')
def change_password(body: PasswordChange, request: Request, _=Depends(_authorized)):
    key = _rate_limit(request, 'password')
    if not _pam_auth('wlanpi', body.current_password):
        failures[key].append(time.monotonic())
        raise HTTPException(status_code=401, detail='The current password is wrong. The password was not changed.')
    failures.pop(key, None)
    _password_checked(body.new_password)
    try:
        wc_identity.set_password(body.new_password)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _password_not_saved(error)
    wc_c5_rf.controller.cancel_all()
    try:
        wc_bluetooth.rpc('cancel_all')
    except (OSError, ValueError):
        pass
    sessions.clear()
    tokens.clear()
    response = JSONResponse({'changed': True})
    response.delete_cookie('wc_session', path='/')
    return response


def _invoke(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except wc_resources.BusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except BlockingIOError as error:
        raise HTTPException(status_code=409, detail='A RADIUS job is using this configuration; stop it before editing') from error
    except (json.JSONDecodeError, UnicodeError) as error:    # both are ValueErrors with a parser's text
        raise HTTPException(status_code=503, detail='The sensor could not read one of its own files. Restart it. If this stays, tell WLAN Commander support what you were doing.') from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (OSError, subprocess.SubprocessError, __import__('httpx').HTTPError) as error:
        raise HTTPException(status_code=503, detail='This part of the sensor did not answer. Wait a moment and try again. If it keeps failing, restart the sensor.') from error


@app.get(API + '/capabilities')
def capabilities(_=Depends(_authorized)):
    return _invoke(wc_capabilities.capabilities)


@app.get(API + '/storage/inspection')
def storage_inspection(_=Depends(_authorized)):
    return _invoke(wc_storage_inspection.inspect)


@app.get(API + '/tools')
def tools(_=Depends(_authorized)):
    return _invoke(wc_resources.call, {'op': 'status'})


@app.post(API + '/tools/{tool}/start')
def tool_start(tool: str, body: ToolStart, _=Depends(_authorized)):
    if tool not in ('profiler', 'kismet', 'scanner', 'capture'):
        raise HTTPException(status_code=404, detail='Unknown tool')
    return _invoke(wc_jobs.start, tool, body.interface, body.frequency)


@app.post(API + '/tools/{tool}/stop')
def tool_stop(tool: str, _=Depends(_authorized)):
    if tool not in ('profiler', 'kismet', 'scanner', 'capture'):
        raise HTTPException(status_code=404, detail='Unknown tool')
    return _invoke(wc_jobs.stop, tool)


@app.get(API + '/servers')
def servers(_=Depends(_authorized)):
    return _invoke(wc_servers.status)


@app.get(API + '/servers/interfaces')
def server_interfaces(_=Depends(_authorized)):
    return _invoke(wc_servers.interfaces)


@app.post(API + '/servers/{server}/start')
def server_start(server: str, body: ServerStart, _=Depends(_authorized)):
    return _invoke(wc_servers.start, server, body.interface)


@app.post(API + '/servers/{server}/stop')
def server_stop(server: str, _=Depends(_authorized)):
    return _invoke(wc_servers.stop, server)


@app.put(API + '/servers/{server}/autostart')
def server_autostart(server: str, body: ServerAutostart, _=Depends(_authorized)):
    return _invoke(wc_servers.set_autostart, server, body.enabled, body.interface)


@app.get(API + '/speed/download')
def browser_speed_download(_=Depends(_authorized)):
    chunk = b'WLAN-Commander-LAN-speed-test\n' * 2048
    count = 16 * 1024 * 1024 // len(chunk)
    return StreamingResponse((chunk for _ in range(count)), media_type='application/octet-stream',
                             headers={'Cache-Control': 'no-store', 'Content-Encoding': 'identity'})


@app.post(API + '/speed/upload')
async def browser_speed_upload(request: Request, _=Depends(_authorized)):
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > 32 * 1024 * 1024:
            raise HTTPException(status_code=413, detail='Maximum upload is 32 MiB')
    return {'bytes_received': total}


@app.get(API + '/reports')
def reports(_=Depends(_authorized)):
    return _invoke(wc_reports.list_reports)


@app.post(API + '/reports/speed')
def speed_report(body: SpeedResult, _=Depends(_authorized)):
    result = _invoke(wc_reports.save_speed, body.download_mbps, body.upload_mbps)
    _invoke(wc_results.create, 'lan-speed', {**result, 'measurement_origin': 'browser-client-reported'})
    return result


@app.delete(API + '/reports/{identifier}')
def remove_report(identifier: str, _=Depends(_authorized)):
    return _invoke(wc_reports.delete_report, identifier)


@app.post(API + '/diagnostics/run')
def diagnostic(body: DiagnosticRequest, _=Depends(_authorized)):
    result = _invoke(wc_diagnostics.run, body.kind, body.target)
    _invoke(wc_results.create, 'diagnostic', {'kind': body.kind, 'target': body.target, 'result': result})
    return result


@app.get(API + '/spectrum')
def spectrum(_=Depends(_authorized)):
    return _invoke(wc_spectrum.status)



import wc_radius_routes
wc_radius_routes.register(app, _authorized, _invoke, API)

@app.get(API + '/radius')
def radius(_=Depends(_authorized)):
    return _invoke(wc_radius.status)


@app.post(API + '/radius/run')
def radius_run(body: RadiusRun, principal=Depends(_authorized)):
    result = _invoke(wc_radius.set_running, body.enabled, body.engine)
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.service.change')
    return result


@app.get(API + '/mode')
def mode(_=Depends(_authorized)):
    return _invoke(wc_modes.call, {'op': 'status'})


@app.post(API + '/mode')
def change_mode(body: ModeChange, _=Depends(_authorized)):
    return _invoke(wc_modes.call, {'op': 'change', 'config': body.model_dump(exclude_none=True)})


@app.get(API + '/health')
def health(_=Depends(_authorized)):
    release = release_info()
    disk = shutil.disk_usage('/data')
    thermal = {}
    for path in Path('/sys/class/thermal').glob('thermal_zone*/temp'):
        try:
            kind = (path.parent / 'type').read_text().strip()
            thermal[kind] = int(path.read_text().strip()) / 1000
        except (OSError, ValueError):
            continue
    monitor = None
    try:
        snapshot = json.loads(Path('/run/wlan-commander/thermal.json').read_text())
        if snapshot.get('schema') == 1:
            monitor = {'sampled_at_ms': snapshot.get('sampled_at_ms'),
                       'stale': abs(time.time() * 1000 - snapshot.get('sampled_at_ms', 0)) > 15000,
                       'cpu_usage_percent': snapshot.get('cpu_usage_percent'),
                       'sensors': snapshot.get('sensors', []),
                       'cooling_devices': snapshot.get('cooling_devices', [])}
    except (OSError, ValueError, TypeError):
        pass
    return {'release': release, 'disk': {'total': disk.total, 'free': disk.free},
            'temperatures_c': thermal, 'thermal_monitor': monitor,
            'time': datetime.now(timezone.utc).isoformat()}


class OrbSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool | None = None
    updates: bool | None = None


class MonitoringSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool


class UserLayerChoice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    artifact_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    drop: list[str] = Field(max_length=200)


class AddonRemoval(BaseModel):
    model_config = ConfigDict(extra='forbid')
    delete_data: bool = False


class MonitoringHold(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reason: str = Field(pattern=r'^(browser-speed|operator)$')
    seconds: int = Field(default=300, ge=1, le=900)


class SpectrumStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    band: str = Field(pattern=r'^[256]$')
    source: str = Field(default='wcn7850', pattern=r'^(wcn7850|wipry|nxt2000|esp_sdr)$')
    boards: list[str] | None = Field(default=None, max_length=6)


class RadiusClient(BaseModel):
    model_config = ConfigDict(extra='forbid')
    address: str = Field(max_length=64)
    secret: str = Field(min_length=8, max_length=128)


class RadiusUser(BaseModel):
    model_config = ConfigDict(extra='forbid')
    password: str | None = Field(default=None, min_length=8, max_length=128)
    method: str | None = Field(default=None, pattern=r'^(pap|peap|ttls|tls)$')
    reply_attributes: dict | None = None


class RadiusSessionAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str = Field(pattern=r'^(coa|disconnect)$')
    connection_token: str = Field(pattern=r'^[0-9]{1,20}$')
    attrs: dict[str, str] = Field(default_factory=dict, max_length=7)


@app.get(API + '/console')
def console(_=Depends(_authorized)):
    return _invoke(wc_console.snapshot)


@app.get(API + '/apps')
def applications(_=Depends(_authorized)):
    return _invoke(wc_console.apps)


@app.get(API + '/health/history')
def health_history(_=Depends(_authorized)):
    return _invoke(wc_console.history)


@app.get(API + '/results')
def results(limit: int = 100, offset: int = 0, _=Depends(_authorized)):
    return _invoke(wc_results.listing, limit, offset)


@app.get(API + '/results/export')
def results_export(_=Depends(_authorized)):
    return JSONResponse(_invoke(wc_results.listing), headers={'Content-Disposition': 'attachment; filename="commander-results.json"'})


@app.get(API + '/results/artifacts/{identifier}')
def artifact(identifier: str, _=Depends(_authorized)):
    path, name = _invoke(wc_results.artifact, identifier)
    return FileResponse(path, filename=wc_results.download_name(name, path.stat().st_mtime), headers={'Cache-Control': 'no-store'})


@app.delete(API + '/results/artifacts/{identifier}')
def artifact_remove(identifier: str, principal=Depends(_authorized)):
    result = _invoke(wc_results.remove, identifier)
    wc_integrations.audit(principal.get('id', 'owner'), 'results.delete')
    return result


@app.get(API + '/monitoring/orb')
def orb_status(_=Depends(_authorized)):
    return _invoke(wc_orb.status)


@app.put(API + '/monitoring/orb')
def orb_configure(body: OrbSettings, _=Depends(_authorized)):
    return _invoke(wc_orb.configure, body.enabled, body.updates)


@app.get(API + '/monitoring/orb/summary')
def orb_summary(_=Depends(_authorized)):
    return {'version': _invoke(wc_orb.cli, 'version'), 'summary': _invoke(wc_orb.cli, 'summary'),
            'source': 'vendor-cli', 'sampled_at': time.time()}


@app.post(API + '/monitoring/orb/link')
def orb_link(_=Depends(_authorized)):
    return _invoke(wc_orb.link)


@app.post(API + '/monitoring/orb/holds')
def orb_hold(body: MonitoringHold, _=Depends(_authorized)):
    return {'token': _invoke(wc_orb.hold, body.reason, body.seconds), 'expires_in': body.seconds}


@app.delete(API + '/monitoring/orb/holds/{token}')
def orb_release(token: str, _=Depends(_authorized)):
    _invoke(wc_orb.release, token)
    return {'released': True}


@app.put(API + '/monitoring/dashboards')
def monitoring_settings(body: MonitoringSettings, request: Request, _=Depends(_authorized)):
    return _invoke(wc_console.monitoring, body.enabled, 'https://' + request.headers['host'])


@app.get(API + '/monitoring/addon')
def monitoring_addon(_=Depends(_authorized)):
    return JSONResponse(_invoke(wc_console.dashboards), headers={'Cache-Control': 'no-store'})


@app.post(API + '/monitoring/addon/download', status_code=202)
def monitoring_addon_download(_=Depends(_authorized)):
    return _invoke(wc_monitoring.start_download)


@app.post(API + '/monitoring/addon/upload', status_code=201)
async def monitoring_addon_upload(request: Request, _=Depends(_authorized)):
    length = request.headers.get('content-length')
    expected = _invoke(wc_monitoring.pin)['bytes']
    if length and (not length.isdecimal() or int(length) != expected):
        raise HTTPException(400, 'This file is not the monitoring add-on this firmware accepts (wrong size)')
    receiver = _invoke(wc_monitoring.Receiver)
    try:
        async for chunk in request.stream():
            _invoke(receiver.feed, chunk)
        return _invoke(receiver.finish)
    except BaseException:
        receiver.abort()
        raise


@app.get(API + '/system/update')
def system_update(_=Depends(_authorized)):
    """The updater's state. With the Install button, also what is prepared and the step a browser started."""
    read = wc_updates.status if wc_parts.INSTALL_BUTTON else wc_updates.current
    return JSONResponse(_invoke(read), headers={'Cache-Control': 'no-store'})


@app.get(API + '/system/user-layer')
def user_layer(_=Depends(_authorized)):
    """What an update will carry, the last preflight and any rollback."""
    return JSONResponse(_invoke(wc_userlayer.status), headers={'Cache-Control': 'no-store'})


@app.post(API + '/system/user-layer/choices')
def user_layer_choice(body: UserLayerChoice, principal=Depends(_authorized)):
    result = _invoke(wc_userlayer.choose, body.artifact_sha256, body.drop)
    wc_integrations.audit(principal.get('id', 'owner'), 'update.drop:' + ','.join(body.drop)[:200])
    return result


@app.post(API + '/monitoring/addon/remove')
def monitoring_addon_remove(body: AddonRemoval, _=Depends(_authorized)):
    return _invoke(wc_console.remove_dashboards, body.delete_data)


@app.put(API + '/apps/cockpit')
def cockpit_settings(body: MonitoringSettings, request: Request, _=Depends(_authorized)):
    return _invoke(wc_console.cockpit, body.enabled, 'https://' + request.headers['host'])


@app.get(API + '/spectrum/session')
def spectrum_session(_=Depends(_authorized)):
    return wc_live_spectrum.status()


@app.post(API + '/spectrum/session')
async def spectrum_start(body: SpectrumStart, _=Depends(_authorized)):
    try:
        return await wc_live_spectrum.start(body.band, body.source, body.boards)
    except wc_resources.BusyError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, RuntimeError) as error:
        raise HTTPException(400, str(error)) from error
    except OSError as error:
        raise HTTPException(503, 'Spectrum helper unavailable') from error


@app.delete(API + '/spectrum/session')
async def spectrum_stop(_=Depends(_authorized)):
    try:
        return await wc_live_spectrum.stop()
    except ValueError as error:
        raise HTTPException(503, str(error)) from error



def _c5_principal(request):
    sid = request.cookies.get('wc_session')
    key = ('browser:'+sid) if sid in sessions else request.headers.get('authorization', '')
    return hashlib.sha256(key.encode()).hexdigest() if key else None


class C5RFStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    board: str = Field(pattern=r'^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$')
    shielding_ack: bool = Field(strict=True)
    mode: str = Field(pattern=r'^(single|traverse|pulse)$')
    waveform: str = Field(default='PACKET', pattern=r'^(PACKET|CW)$')
    backoff_qdb: int = Field(default=80, ge=0, le=80, strict=True)
    request_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    channel: int | None = Field(default=None, ge=1, le=165, strict=True)
    duration_ms: int | None = Field(default=None, ge=1, le=30000, strict=True)
    band: str | None = Field(default=None, pattern=r'^(24|5)$')
    speed: str | None = Field(default=None, pattern=r'^(fast|slow)$')
    on_ms: int | None = Field(default=None, ge=1, le=30000, strict=True)
    off_ms: int | None = Field(default=None, ge=1, le=30000, strict=True)
    count: int | None = Field(default=None, ge=1, le=30, strict=True)


def _c5_error(error):
    status = 403 if isinstance(error, PermissionError) else 409 if isinstance(error, wc_resources.BusyError) else 503 if isinstance(error, (OSError, TimeoutError)) else 400
    raise HTTPException(status, str(error)[:512]) from error


@app.get(API+'/c5')
def c5_inventory(_=Depends(_authorized)):
    return _invoke(wc_c5.inventory)


@app.get(API+'/c5/firmware/{kind}')
def c5_firmware_download(kind: str, _=Depends(_authorized)):
    path = _invoke(wc_c5_firmware.download, kind)
    return FileResponse(path, filename=path.name, headers={'Cache-Control': 'no-store'})


def _c5_upgrade_owner(principal=Depends(_authorized)):
    if principal.get('kind') not in ('browser', 'native'):
        raise HTTPException(403, 'Device owner sign-in required for firmware changes')
    return principal


class C5Upgrade(BaseModel):
    model_config = ConfigDict(extra='forbid')
    board: str = Field(pattern=r'^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$')
    confirm_board: str = Field(pattern=r'^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$')
    request_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    expected_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    # The version on the board, when it is newer than the one this sensor writes and the owner wants the older one.
    replace_newer: str | None = Field(default=None, pattern=r'^20[0-9]{2}(\.[0-9]{1,3}){2}(\+[0-9A-Za-z.]{1,40})?$')


@app.get(API+'/c5/upgrades')
def c5_upgrade_status(_=Depends(_c5_upgrade_owner)):
    return _invoke(wc_c5_updater.listing)


@app.post(API+'/c5/upgrades')
def c5_upgrade_start(body: C5Upgrade, request: Request, _=Depends(_c5_upgrade_owner)):
    try:
        return wc_c5_updater.start(_c5_principal(request), **body.model_dump(exclude_none=True))
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.get(API+'/c5/upgrades/{identifier}/backup')
def c5_upgrade_backup(identifier: str, _=Depends(_c5_upgrade_owner)):
    path = _invoke(wc_c5_updater.backup_download, identifier)
    state = wc_c5_updater.load(identifier)
    return FileResponse(path, filename='esp32-c5-'+state['board'].replace(':','')+'-original.bin', headers={'Cache-Control':'no-store'})


@app.post(API+'/c5/upgrades/{identifier}/restore')
def c5_upgrade_restore(identifier: str, body: C5Upgrade, request: Request, _=Depends(_c5_upgrade_owner)):
    try:
        return wc_c5_updater.start(_c5_principal(request), **body.model_dump(exclude={'replace_newer'}), restore_from=identifier)
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.get(API+'/c5/updater-serial-source')
def c5_updater_serial_source(_=Depends(_c5_upgrade_owner)):
    return FileResponse(wc_c5_updater.TOOL_DOWNLOADS/'esptool-source.tar.gz',filename='esptool-source.tar.gz',headers={'Cache-Control':'no-store'})


@app.get(API+'/c5/updater-source')
def c5_updater_tool_source(_=Depends(_c5_upgrade_owner)):
    return FileResponse(wc_c5_updater.TOOL_DOWNLOADS/'openocd-source.tar.gz',filename='openocd-esp32-source.tar.gz',headers={'Cache-Control':'no-store'})


class C5RFApproval(BaseModel):
    model_config = ConfigDict(extra='forbid')
    board: str = Field(pattern=r'^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$')
    permit: str = Field(min_length=140, max_length=140)


class DeviceAccessCode(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(min_length=140, max_length=140)


@app.get(API+'/features')
def device_features(_=Depends(_c5_upgrade_owner)):
    return _invoke(wc_rf_approval.features)


@app.post(API+'/features/grants')
def device_access_install(body: DeviceAccessCode, _=Depends(_c5_upgrade_owner)):
    try:
        return wc_rf_approval.install_access(body.code)
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.get(API+'/c5/rf/approval/{board}')
def c5_rf_approval_status(board: str, _=Depends(_authorized)):
    return _invoke(wc_rf_approval.status, board)


@app.post(API+'/c5/rf/approval')
def c5_rf_approval_install(body: C5RFApproval, _=Depends(_c5_upgrade_owner)):
    try:
        return wc_rf_approval.install(body.board, body.permit)
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.get(API+'/c5/rf')
def c5_rf_status(request: Request, _=Depends(_authorized)):
    return wc_c5_rf.controller.status(_c5_principal(request))


@app.post(API+'/c5/rf')
async def c5_rf_start(body: C5RFStart, request: Request, _=Depends(_authorized)):
    try:
        return await wc_c5_rf.controller.start(_c5_principal(request), body.model_dump(exclude_none=True))
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.post(API+'/c5/rf/{identifier}/heartbeat')
async def c5_rf_heartbeat(identifier: str, request: Request, _=Depends(_authorized)):
    try:
        return await wc_c5_rf.controller.heartbeat(identifier, _c5_principal(request))
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.delete(API+'/c5/rf/{identifier}')
async def c5_rf_stop(identifier: str, request: Request, _=Depends(_authorized)):
    try:
        return await wc_c5_rf.controller.stop(identifier, _c5_principal(request))
    except (ValueError, PermissionError, OSError, TimeoutError) as error:
        _c5_error(error)


@app.get(API + '/radius/{engine}/configuration')
def radius_configuration(engine: str, _=Depends(_authorized)):
    return _invoke(wc_radius_config.listing, engine)


@app.put(API + '/radius/management-api')
def radius_management(body: MonitoringSettings, principal=Depends(_authorized)):
    result = _invoke(wc_radius_api.configure, body.enabled)
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.management')
    return result


@app.get(API + '/radius/read/{path:path}')
def radius_read(path: str, _=Depends(_authorized)):
    return _invoke(wc_radius_api.read, path)


@app.post(API + '/radius/sessions/{identifier}/action')
def radius_action(identifier: str, body: RadiusSessionAction, principal=Depends(_authorized)):
    result = _invoke(wc_radius_api.session_action, identifier, body.action, int(body.connection_token), body.attrs)
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.action')
    return result


@app.put(API + '/radius/{engine}/clients/{identifier}')
def radius_client(engine: str, identifier: str, body: RadiusClient, principal=Depends(_authorized)):
    result = _invoke(wc_radius_config.update, engine, 'clients', identifier, body.model_dump())
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.client')
    return result


@app.put(API + '/radius/{engine}/users/{identifier}')
def radius_user(engine: str, identifier: str, body: RadiusUser, principal=Depends(_authorized)):
    result = _invoke(wc_radius_config.update, engine, 'users', identifier, body.model_dump(exclude_none=True, exclude_unset=True))
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.user')
    return result


@app.delete(API + '/radius/{engine}/{kind}/{identifier}')
def radius_entry_delete(engine: str, kind: str, identifier: str, principal=Depends(_authorized)):
    result = _invoke(wc_radius_config.update, engine, kind, identifier)
    wc_integrations.audit(principal.get('id', 'owner'), 'radius.entry_delete')
    return result


@app.get('/internal/metrics', include_in_schema=False)
def metrics(request: Request):
    if not request.client or request.client.host not in ('127.0.0.1', '::1'):
        raise HTTPException(403, 'Local metrics collector only')
    return PlainTextResponse(wc_console.metrics(), media_type='text/plain; version=0.0.4')


@app.get(API + '/events')
async def events(request: Request, _=Depends(_authorized)):
    async def stream():
        while not await request.is_disconnected():
            try:
                _authorized(request)
                value = await asyncio.to_thread(wc_console.snapshot)
                yield 'event: status\ndata: ' + json.dumps(value) + '\n\n'
            except HTTPException:
                yield 'event: expired\ndata: {}\n\n'
                return
            await asyncio.sleep(5)
    return StreamingResponse(stream(), media_type='text/event-stream', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@app.api_route('/tools/{tool}/{path:path}', methods=['GET', 'HEAD', 'POST', 'PUT', 'DELETE', 'PATCH'], include_in_schema=False)
async def expert(request: Request, tool: str, path: str):
    # Upstream credentials only grant read-only/Viewer access. Read-only search
    # endpoints may use POST; validate their Origin without exposing a master key.
    if request.method not in ('GET', 'HEAD'):
        if not request.headers.get('origin'):
            raise HTTPException(403, 'Same-origin expert request required')
        _same_origin(request)
    identity = _authorized(Request({**request.scope, 'method': 'GET'}))
    return await wc_gateway.proxy(request, tool, path, identity)


@app.websocket('/tools/{tool}/{path:path}')
async def expert_socket(websocket: WebSocket, tool: str, path: str):
    sid = websocket.cookies.get('wc_session')
    def valid():
        item = sessions.get(sid)
        now = time.monotonic()
        return bool(item and now - item['last'] <= IDLE_SECONDS and now - item['issued'] <= MAX_SESSION_SECONDS)
    if not valid() or websocket.headers.get('origin') != 'https://' + websocket.headers.get('host', ''):
        await websocket.close(code=1008)
        return
    try:
        await wc_gateway.websocket_proxy(websocket, tool, path,
                  {'username': sessions[sid]['username']}, valid)
    except (HTTPException, WebSocketDisconnect):
        try:
            await websocket.close(code=1008)
        except RuntimeError:
            pass


@app.get('/')
def home():
    return FileResponse(ASSETS / 'console/index.html', headers={'Cache-Control': 'no-store'})


@app.get('/legacy', include_in_schema=False)
def legacy_console():
    return FileResponse(ASSETS / 'index.html', headers={'Cache-Control': 'no-store'})


@app.get('/guide/usb-setup', include_in_schema=False)
def usb_setup_guide():
    return FileResponse(ASSETS / 'usb-setup-guide.html')


import wc_standalone_api
wc_standalone_api.register(app, _authorized, _invoke, API, release_version)

app.mount('/assets', StaticFiles(directory=str(ASSETS / 'assets')), name='assets')
app.mount('/console/assets', StaticFiles(directory=str(ASSETS / 'console/assets')), name='console-assets')


class DisplaySettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool
    profile: str = Field(pattern=r'^(cuqi-mhs35|gl-be10000-st7789p3-cst3530)$')
    orientation: int = Field(ge=0, le=180)
    refresh_hz: int | None = Field(default=None, strict=True)
    brightness: int | None = Field(default=None, ge=1, le=120, strict=True)


def _display_owner(principal=Depends(_authorized)):
    if principal.get('kind') != 'browser':
        raise HTTPException(403, 'Owner browser session required')
    return principal


@app.get(API + '/device/display')
def display_settings(_=Depends(_display_owner)):
    import wc_display
    return _invoke(wc_display.status)


@app.put(API + '/device/display')
def display_configure(body: DisplaySettings, _=Depends(_display_owner)):
    import wc_display
    return _invoke(wc_display.configure, **body.model_dump(exclude_none=True))


@app.delete(API + '/device/display/calibration')
def display_recalibrate(_=Depends(_display_owner)):
    import wc_display
    return _invoke(wc_display.recalibrate)


wc_updates.register(app, _display_owner, _invoke, API)


class WifiJoin(BaseModel):
    """`network` is an id from the scan; `name` is a network that does not show itself."""
    model_config = ConfigDict(extra='forbid')
    network: str | None = Field(default=None, pattern=r'^([0-9a-f]{2}){1,32}$')
    name: str | None = Field(default=None, max_length=256)
    password: str | None = None     # wc_management.check: a refusal by FastAPI would repeat it


class WifiChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    change: str = Field(pattern=r'^[0-9a-f]{32}$')


def _wifi(action, function, *arguments):
    if not wc_parts.WIFI_PAGE:
        raise HTTPException(404, 'Not Found')
    result = _invoke(function, *arguments)
    if action:
        wc_integrations.audit('owner', 'wifi.' + action)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


def _ingress(request):
    return request.headers.get('x-wc-ingress', '')


@app.get(API + '/device/wifi')
def wifi_status(request: Request, _=Depends(_display_owner)):
    return _wifi(None, wc_wifi.status, _ingress(request))


@app.post(API + '/device/wifi/scan')
def wifi_scan(request: Request, _=Depends(_display_owner)):
    return _wifi(None, wc_wifi.scan)


@app.post(API + '/device/wifi/join')
def wifi_join(body: WifiJoin, request: Request, _=Depends(_display_owner)):
    return _wifi('join', wc_wifi.join, _ingress(request), body.network, body.name, body.password)


@app.post(API + '/device/wifi/keep')
def wifi_keep(body: WifiChange, request: Request, _=Depends(_display_owner)):
    return _wifi('keep', wc_wifi.answer, body.change, 'keep', _ingress(request))


@app.post(API + '/device/wifi/back')
def wifi_back(body: WifiChange, request: Request, _=Depends(_display_owner)):
    return _wifi('back', wc_wifi.answer, body.change, 'back', _ingress(request))


@app.delete(API + '/device/wifi/network')
def wifi_forget(request: Request, _=Depends(_display_owner)):
    return _wifi('forget', wc_wifi.forget, _ingress(request))


def _bluetooth_key(request: Request):
    return hashlib.sha256(('bluetooth:'+request.cookies.get('wc_session', '')).encode()).hexdigest()


def _bluetooth_call(request, operation, **values):
    try:
        return _invoke(wc_bluetooth.rpc, operation, _bluetooth_key(request), **values)
    except HTTPException as error:
        if error.status_code == 400 and isinstance(error.__cause__, wc_bluetooth.Conflict):
            raise HTTPException(409, error.detail) from error
        raise


class BluetoothScan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    adapter: str = Field(pattern=r'^hci\d{1,3}$')


class BluetoothDevice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    device: str = Field(pattern=r'^hci\d{1,3}_[0-9A-F]{12}$')


class BluetoothAnswer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    prompt: str = Field(pattern=r'^[0-9a-f]{32}$')
    accept: bool
    code: str | None = Field(default=None, max_length=16)


@app.get(API + '/device/bluetooth')
def bluetooth_status(request: Request, _=Depends(_display_owner)):
    return _bluetooth_call(request, 'status')


@app.post(API + '/device/bluetooth/scan')
def bluetooth_scan(body: BluetoothScan, request: Request, _=Depends(_display_owner)):
    return _bluetooth_call(request, 'scan', **body.model_dump())


@app.delete(API + '/device/bluetooth/pairing')
def bluetooth_cancel(request: Request, _=Depends(_display_owner)):
    wc_bluetooth.cancel_owner(_bluetooth_key(request))
    return {'canceled': True}


@app.post(API + '/device/bluetooth/answer')
def bluetooth_answer(body: BluetoothAnswer, request: Request, _=Depends(_display_owner)):
    return _bluetooth_call(request, 'answer', **body.model_dump())


@app.post(API + '/device/bluetooth/{action}')
def bluetooth_device_action(action: str, body: BluetoothDevice, request: Request, _=Depends(_display_owner)):
    if action not in ('pair', 'connect', 'disconnect', 'forget'):
        raise HTTPException(404, 'Unknown Bluetooth action')
    return _bluetooth_call(request, action, **body.model_dump())

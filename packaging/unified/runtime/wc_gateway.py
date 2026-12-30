"""Fixed private upstreams, never a general proxy; credentials stay on the Pi."""
import asyncio
import json
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qsl, urlencode

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse, Response
from wc_identity import atomic

CONFIG = Path('/data/settings/console')
TARGETS = {'kismet': 'http://127.0.0.1:2501', 'grafana': 'http://127.0.0.1:3000', 'cockpit': 'http://127.0.0.1:9091'}
STRIP = {'authorization', 'cookie', 'host', 'connection', 'upgrade', 'proxy-authorization',
         'x-api-key', 'x-webauth-user', 'x-webauth-role', 'x-forwarded-for', 'x-forwarded-host',
         'x-forwarded-proto', 'transfer-encoding', 'content-length'}


def target(tool, path, query):
    if tool not in TARGETS or any(p in ('.', '..') for p in path.split('/')) or any(c in path for c in '\\%?#\0'):
        raise HTTPException(404, 'Unknown expert view')
    # Caller-supplied tokens must never override our limited upstream identity.
    parameters = [(key, value) for key, value in parse_qsl(query, keep_blank_values=True)
                  if key.lower() not in ('kismet', 'user', 'password', 'api_key', 'token')]
    suffix = '?' + urlencode(parameters) if parameters else ''
    return TARGETS[tool] + '/tools/' + tool + '/' + path + suffix


def credentials(tool, username, path="", method="GET"):
    if tool == 'kismet':
        # Kismet's public routes require its empty role; sending a readonly
        # token makes the vendor reject them. Keep this exact GET allowlist
        # behind the Commander session, without adding any admin identity.
        if method == 'GET' and path in ('dynamic.js', 'dynamic.json', 'session/check_setup_ok', 'system/user_status.json'):
            return {}
        try:
            token = (CONFIG / 'kismet-read-token').read_text().strip()
        except OSError as error:
            raise HTTPException(503, 'Start Kismet through Commander first') from error
        if not token or any(c in token for c in '\r\n;'):
            raise HTTPException(503, 'Invalid private explorer configuration')
        return {'Cookie': 'KISMET=' + token}
    if tool == 'grafana':
        # Never map a Commander account to Grafana's built-in admin.
        return {'X-WEBAUTH-USER': 'commander-viewer'}
    if tool == 'cockpit':
        return {}  # Cockpit authenticates independently with the system PAM stack.
    raise HTTPException(404, 'Unknown expert view')


def prepare_kismet(home):
    """Use the vendor role API, not an invented settings-file format."""
    CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
    password_path = CONFIG / 'kismet-admin-password'
    if not password_path.exists():
        atomic(password_path, secrets.token_hex(32))
    auth = Path(home) / '.kismet/kismet_httpd.conf'
    if auth.exists() and not auth.read_text().startswith('# Managed by WLAN Commander\n'):
        raise ValueError('Existing Kismet credentials require explicit migration; no files were replaced')
    atomic(auth, '# Managed by WLAN Commander\nhttpd_username=commander\nhttpd_password=' + password_path.read_text().strip() + '\n')
    override = CONFIG / 'kismet-commander.conf'
    atomic(override, 'httpd_bind_address=127.0.0.1\nhttpd_uri_prefix=/tools/kismet\n')
    return ['--homedir', str(home), '--override', str(override)]


def ready_kismet():
    with httpx.Client(base_url=TARGETS['kismet'], timeout=2, trust_env=False,
                      auth=('commander', (CONFIG / 'kismet-admin-password').read_text().strip())) as client:
        # Regenerate a short-lived private read token for every Kismet launch.
        result = client.post('/tools/kismet/auth/apikey/generate.cmd',
                             json={'name': 'commander-read-' + secrets.token_hex(8), 'role': 'readonly', 'duration': 86400})
        result.raise_for_status()
        token = result.text.strip()
        if not token or len(token) > 4096 or any(c in token for c in '\r\n;'):
            raise ValueError('Kismet returned an invalid private read token')
        atomic(CONFIG / 'kismet-read-token', token)


async def proxy(request, tool, path, identity):
    # The vendor UI checks its admin-login endpoint even for a read-only view.
    # Validate our actual read-only session instead; never promote its role.
    upstream_path = 'session/check_session' if tool == 'kismet' and request.method == 'GET' and path == 'session/check_login' else path
    url = target(tool, upstream_path, request.url.query)
    headers = {key: value.encode('latin-1') for key, value in request.headers.items() if key.lower() not in STRIP and not key.lower().startswith(('x-wc-', 'x-webauth-'))}
    headers.update(credentials(tool, identity['username'], path, request.method))
    if tool == 'cockpit':
        if request.headers.get('authorization', '').startswith('Basic '):
            headers['Authorization'] = request.headers['authorization']
        if request.cookies.get('cockpit'):
            from http.cookies import SimpleCookie
            cookie = SimpleCookie(); cookie['cockpit'] = request.cookies['cockpit']
            headers['Cookie'] = cookie.output(header='').strip()
    headers['Host'] = request.headers.get('host', '')
    headers['X-Forwarded-Proto'] = 'https'
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4 * 1024 * 1024:
            raise HTTPException(413, 'Expert request exceeds 4 MiB')
    client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=60), trust_env=False, follow_redirects=False)
    try:
        upstream = await client.send(client.build_request(request.method, url, headers=headers, content=bytes(body)), stream=True)
    except httpx.HTTPError as error:
        await client.aclose()
        raise HTTPException(503, 'Tool is not running; return to Commander to start it') from error
    response_headers = {key: value for key, value in upstream.headers.items()
                        if key.lower() not in STRIP | {'set-cookie', 'content-security-policy', 'content-encoding'}}
    if tool == 'cockpit':
        from http.cookies import SimpleCookie
        for raw in upstream.headers.get_list('set-cookie'):
            cookie = SimpleCookie(); cookie.load(raw)
            if set(cookie) == {'cockpit'}:
                cookie['cockpit']['path'] = '/tools/cockpit/'
                cookie['cockpit']['secure'] = True
                cookie['cockpit']['httponly'] = True
                cookie['cockpit']['samesite'] = 'Strict'
                response_headers['set-cookie'] = cookie.output(header='').strip()
    location = response_headers.get('location')
    if location and location.startswith(('http://', 'https://', '//')):
        if location.startswith(TARGETS[tool] + '/'):
            response_headers['location'] = location[len(TARGETS[tool]):]
        else:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(502, 'Tool attempted a redirect outside its private gateway')
    if upstream.headers.get('content-type', '').startswith('text/html'):
        content = bytearray()
        try:
            async for chunk in upstream.aiter_bytes():
                content.extend(chunk)
                if len(content) > 8 * 1024 * 1024:
                    raise HTTPException(502, 'Expert page exceeded its size limit')
            markup = bytes(content).replace(b'</head>', b'<link rel="stylesheet" href="/assets/expert.css"><script defer src="/assets/expert.js"></script></head>', 1)
            return Response(markup, upstream.status_code, headers=response_headers)
        finally:
            await upstream.aclose()
            await client.aclose()
    async def chunks():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
    return StreamingResponse(chunks(), status_code=upstream.status_code, headers=response_headers)


async def websocket_proxy(websocket, tool, path, identity, valid):
    from websockets.asyncio.client import connect
    url = target(tool, path, websocket.url.query).replace('http://', 'ws://', 1)
    headers = credentials(tool, identity['username'])
    if tool == 'cockpit' and websocket.cookies.get('cockpit'):
        from http.cookies import SimpleCookie
        cookie = SimpleCookie(); cookie['cockpit'] = websocket.cookies['cockpit']
        headers['Cookie'] = cookie.output(header='').strip()
    started = time.monotonic()
    try:
        async with connect(url, additional_headers=headers,
                           origin='https://' + websocket.headers['host'],
                           subprotocols=['cockpit1'] if tool == 'cockpit' else None,
                           max_size=1024 * 1024, max_queue=8, open_timeout=5) as upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)
            async def from_browser():
                while True:
                    message = await websocket.receive()
                    if message['type'] == 'websocket.disconnect':
                        return
                    await upstream.send(message.get('text') if message.get('text') is not None else message['bytes'])
            async def from_tool():
                async for message in upstream:
                    await (websocket.send_text(message) if isinstance(message, str) else websocket.send_bytes(message))
            async def watchdog():
                while True:
                    await asyncio.sleep(5)
                    if not valid() or time.monotonic() - started >= 3600:
                        await websocket.close(code=1008, reason='Commander session expired')
                        return
            tasks = [asyncio.create_task(fn()) for fn in (from_browser, from_tool, watchdog)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, TimeoutError, __import__('websockets').exceptions.WebSocketException):
        await websocket.close(code=1011, reason='Tool unavailable')

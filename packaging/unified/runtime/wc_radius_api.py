"""Private CfreeRADIUS API broker; fixed reads and verified reverse-CoA actions."""
import fcntl
import json
import re
import secrets

import httpx
import wc_radius
import wc_results
from wc_identity import atomic, read_state

READS = {'stats', 'stats/detail', 'stats/clients', 'stats/workers', 'listeners', 'servers', 'modules',
         'accounting/sessions', 'accounting/events', 'accounting/auth-events', 'radsec/connections', 'parity'}
ATTRS = {'Class', 'Filter-Id', 'Tunnel-Type', 'Tunnel-Medium-Type', 'Tunnel-Private-Group-Id', 'Session-Timeout', 'Idle-Timeout'}


def configure(enabled):
    if type(enabled) is not bool or read_state().get('mode') != 'configured':
        raise ValueError('Claim this sensor before configuring the private API')
    wc_radius.initialize()
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if wc_radius.status()['cfreeradius']['active']:
            raise ValueError('Stop CfreeRADIUS before changing its management API')
        config = wc_radius.DATA / 'cfreeradius/cfreeradius.conf'
        original = config.read_text()
        marker = '# Commander private API\n'
        include = '$INCLUDE wc-console-api.conf\n'
        if marker + include in original:
            updated = original
        elif re.search(r'api\s*\{\s*enabled\s*=\s*no\s*\}', original):
            updated = re.sub(r'api\s*\{\s*enabled\s*=\s*no\s*\}', marker + include, original, count=1)
        else:
            raise ValueError('Existing custom API configuration needs explicit migration; it was preserved')
        base = wc_radius.DATA / 'cfreeradius'
        key = base / 'wc-console-api-key'
        if not key.exists():
            atomic(key, secrets.token_hex(32) + '\n')
        token = key.read_text().strip()
        if not re.fullmatch('[0-9a-f]{64}', token):
            raise ValueError('Invalid private API credential')
        atomic(base / 'wc-console-api.conf', 'api {\n    enabled = ' + ('yes' if enabled else 'no') +
               '\n    bind = 127.0.0.1\n    port = 8080\n    rate_limit = 60\n    api_keys {\n'
               '        commander = "' + token + '" # role = admin\n    }\n}\n')
        atomic(config, updated, mode=0o640)
    return {'enabled': enabled, 'restart_required': True, 'bind': 'loopback'}


def scrub(value):
    if isinstance(value, dict):
        return {key: str(item) if key in ('connection_token', 'listener_token') and isinstance(item, int) else
                '[redacted]' if any(word in key.lower() for word in
                ('secret', 'password', 'api_key', 'private_key', 'jwt')) else scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def request(path, method='GET', body=None):
    key = wc_radius.DATA / 'cfreeradius/wc-console-api-key'
    if not key.is_file():
        raise ValueError('Live views are turned off. Turn them on under RADIUS, Advanced.')
    if not wc_radius.status()['cfreeradius']['active']:
        raise ValueError('CfreeRADIUS is not running. Start it under RADIUS, Overview.')
    with httpx.Client(base_url='http://127.0.0.1:8080', trust_env=False, timeout=12,
                      headers={'X-API-Key': key.read_text().strip()}) as client:
        with client.stream(method, '/api/v1/' + path, json=body) as response:
            if response.status_code >= 400:
                raise ValueError('CfreeRADIUS refused this. Its reason is under RADIUS, Advanced, Engine logs.')
            content = bytearray()
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > 4 * 1024 * 1024:
                    raise ValueError('RADIUS API response exceeded its size limit')
            return scrub(json.loads(content))


def read(path):
    if path not in READS:
        raise ValueError('Unsupported RADIUS read')
    return request(path)


def session_action(identifier, action, connection_token, attrs):
    if not re.fullmatch(r'[A-Za-z0-9_.:@-]{1,128}', identifier) or action not in ('coa', 'disconnect'):
        raise ValueError('Invalid accounting action')
    if type(connection_token) is not int or not 0 < connection_token < 2 ** 64:
        raise ValueError('Select a live RadSec connection')
    if not isinstance(attrs, dict) or set(attrs) - ATTRS or any(
        not isinstance(v, str) or not 1 <= len(v) <= 253 or any(ord(c) < 32 for c in v) for v in attrs.values()):
        raise ValueError('Unsupported CoA attributes')
    if action == 'coa' and not attrs:
        raise ValueError('CoA requires explicit change attributes')
    if action == 'disconnect' and attrs:
        raise ValueError('Disconnect does not accept change attributes')
    peers = read('radsec/connections')
    connection = next((item for item in peers.get('connections', [])
                       if str(item.get('connection_token')) == str(connection_token)), None)
    if not connection or connection.get('ready_for_reverse_coa') is not True:
        raise ValueError('Selected RadSec connection is not ready for reverse CoA')
    sessions = read('accounting/sessions')
    # radacctid is the accounting API's row identifier. The NAS IP belongs to
    # the AP, while the RadSec peer can be its controller; comparing the two
    # rejects valid SmartZone reverse-CoA routes.
    session = next((item for item in sessions.get('sessions', [])
                    if str(item.get('radacctid')) == identifier), None)
    if not session or session.get('active') is not True or session.get('current') is not True or session.get('stale') is True:
        raise ValueError('Select a current active accounting session')
    bound_id = session.get('radsec_connection_id')
    if bound_id and connection.get('connection_id') != bound_id:
        raise ValueError('Selected RadSec connection differs from this session\'s recorded TLS connection')
    # A controller may kick the phone without forwarding Accounting Stop. In
    # that case the row still looks active, but repeating Disconnect against
    # the already gone session can crash this lab SmartZone build.
    if action == 'disconnect' and any(
        run.get('metadata', {}).get('action') == 'disconnect' and
        run.get('metadata', {}).get('session_id') == identifier
        for run in wc_results.listing(limit=100, kind='radius')['runs']
    ):
        raise ValueError('Disconnect already sent for this accounting row; wait for a new session')
    response = request('accounting/sessions/' + identifier + '/' + action, 'POST',
                       {'listener': connection['listener_name'], 'connection_token': connection_token,
                        'peer_ip': connection['peer_ip'], 'attrs': attrs, 'timeout_ms': 3000})
    # Preserve the vendor ACK/NAK/no-reply outcome; do not infer success from send.
    wc_results.create('radius', {'action': action, 'session_id': identifier,
                                'connection_token': connection_token, 'response': response})
    return response

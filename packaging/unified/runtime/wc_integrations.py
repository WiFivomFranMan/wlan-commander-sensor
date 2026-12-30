"""Persistent, scoped machine credentials and a bounded audit trail.

This store contains hashes, never reusable API credentials. Owner operations are
provided by the portal's existing authenticated/CSRF-protected browser session.
"""
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import time

ROOT = Path('/data/settings/integrations')
SCOPES = {'health:read', 'results:read', 'artifacts:read', 'scan:run',
          'capture:run', 'network:run', 'radius:read', 'radius:write', 'radius:control', 'radius:test', 'radius:secrets'}
AUDIT_LIMIT = 5000
LAST_USED_SECONDS = 600


SCHEMA = ('CREATE TABLE IF NOT EXISTS credentials '
          '(id TEXT PRIMARY KEY, name TEXT, hash TEXT, created REAL, '
          'expires REAL, revoked REAL, last_used REAL, grants TEXT)',
          'CREATE TABLE IF NOT EXISTS audit '
          '(sequence INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, '
          'principal TEXT, action TEXT, subject TEXT, outcome TEXT)',
          'CREATE TABLE IF NOT EXISTS jobs '
          '(id TEXT PRIMARY KEY, principal TEXT, request_id TEXT, created REAL, '
          'updated REAL, state TEXT, spec TEXT, result TEXT, '
          'UNIQUE(principal, request_id))',
          # MQTT's outbound job-event queue; created here, once per process,
          # instead of by every enqueue, dequeue and status call.
          'CREATE TABLE IF NOT EXISTS mqtt_events(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, body TEXT)')
_ready = set()


def _prepare(path):
    """Directory/file modes, WAL and schema, once per process and path.

    A same-mode chmod still rewrites the inode, and these opens happen on
    every authenticated request, so only correct modes that are wrong.
    """
    if path in _ready and path.exists():
        return
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    if ROOT.stat().st_mode & 0o777 != 0o700:
        ROOT.chmod(0o700)
    db = sqlite3.connect(path, timeout=10)
    try:
        if path.stat().st_mode & 0o777 != 0o600:
            path.chmod(0o600)
        db.execute('PRAGMA journal_mode=WAL')
        for statement in SCHEMA:
            db.execute(statement)
        db.commit()
    finally:
        db.close()
    _ready.add(path)


@contextmanager
def database():
    path = ROOT / 'integrations.sqlite'
    _prepare(path)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def queue_connection():
    """A long-lived autocommit reader for the automation worker's job poll.

    Opening and closing the database every second created and deleted its
    WAL and shared-memory files each time; one open connection keeps them.
    """
    path = ROOT / 'integrations.sqlite'
    _prepare(path)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def _audit(db, principal, action, subject, outcome='ok'):
    # Callers pass fixed actions and opaque IDs, not request bodies or exceptions.
    db.execute('INSERT INTO audit(created,principal,action,subject,outcome) VALUES (?,?,?,?,?)',
               (time.time(), principal, action, subject, outcome))
    db.execute('DELETE FROM audit WHERE sequence <= '
               '(SELECT MAX(sequence)-? FROM audit)', (AUDIT_LIMIT,))


def audit(principal, action, subject='', outcome='ok'):
    with database() as db:
        _audit(db, principal, action, subject, outcome)


def audit_listing():
    with database() as db:
        return [dict(row) for row in db.execute('SELECT * FROM audit ORDER BY sequence DESC LIMIT 100')]


def _public(row):
    value = dict(row)
    value.pop('hash', None)
    value['grants'] = json.loads(value['grants'])
    return value


def listing():
    with database() as db:
        return [_public(row) for row in db.execute('SELECT * FROM credentials ORDER BY created DESC LIMIT 100')]


def create(name, scopes=None, interfaces=None, networks=None, days=90, max_seconds=900):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 64 or any(ord(c) < 32 for c in name):
        raise ValueError('Enter a credential name of 1–64 characters')
    scopes = scopes if scopes is not None else ['health:read', 'results:read']
    interfaces, networks = interfaces or [], networks or []
    if not isinstance(scopes, list) or not scopes or set(scopes) - SCOPES:
        raise ValueError('Select supported permissions')
    if not isinstance(interfaces, list) or len(interfaces) > 32 or any(
            not isinstance(item, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', item) for item in interfaces):
        raise ValueError('Invalid interface grant')
    if not isinstance(networks, list) or len(networks) > 32:
        raise ValueError('Invalid target network grant')
    try:
        networks = sorted({str(ipaddress.ip_network(item, strict=True)) for item in networks})
    except (ValueError, TypeError) as error:
        raise ValueError('Use explicit target CIDRs, such as 192.0.2.0/24') from error
    if type(days) is not int or not 1 <= days <= 365 or type(max_seconds) is not int or not 1 <= max_seconds <= 900:
        raise ValueError('Expiry must be 1–365 days; job duration 1–900 seconds')
    if set(scopes) & {'scan:run', 'capture:run'} and not interfaces:
        raise ValueError('Grant at least one interface for radio tests')
    if 'network:run' in scopes and not networks:
        raise ValueError('Grant target networks for network tests')
    identifier = secrets.token_hex(16)
    secret = 'wci_' + identifier + '_' + secrets.token_urlsafe(32)
    now = time.time()
    grants = {'scopes': sorted(set(scopes)), 'interfaces': sorted(set(interfaces)),
              'networks': networks, 'max_seconds': max_seconds}
    with database() as db:
        if db.execute('SELECT COUNT(*) FROM credentials WHERE revoked IS NULL').fetchone()[0] >= 100:
            raise ValueError('Revoke an existing credential before adding more')
        db.execute('INSERT INTO credentials VALUES (?,?,?,?,?,NULL,NULL,?)',
                   (identifier, name.strip(), hashlib.sha256(secret.encode()).hexdigest(), now,
                    now + days * 86400, json.dumps(grants)))
        _audit(db, 'owner', 'credential.create', identifier)
    return {'id': identifier, 'secret': secret, 'expires': now + days * 86400, 'grants': grants}


def authenticate(secret):
    if not isinstance(secret, str) or not re.fullmatch(r'wci_[0-9a-f]{32}_[A-Za-z0-9_-]{43}', secret):
        return None
    identifier = secret.split('_')[1]
    now = time.time()
    with database() as db:
        row = db.execute('SELECT * FROM credentials WHERE id=?', (identifier,)).fetchone()
        if row is None or row['revoked'] is not None or now >= row['expires'] or now < row['created']:
            return None
        import hmac
        if not hmac.compare_digest(row['hash'], hashlib.sha256(secret.encode()).hexdigest()):
            return None
        # Coalesced: each update is a durable SQLite commit on DATA.
        if row['last_used'] is None or now - row['last_used'] >= LAST_USED_SECONDS:
            db.execute('UPDATE credentials SET last_used=? WHERE id=?', (now, identifier))
        return {'kind': 'integration', 'id': identifier, 'name': row['name'],
                **json.loads(row['grants'])}


def principal(identifier):
    with database() as db:
        row = db.execute('SELECT * FROM credentials WHERE id=?', (identifier,)).fetchone()
    if row is None or row['revoked'] is not None or not row['created'] <= time.time() < row['expires']:
        return None
    return {'kind': 'integration', 'id': identifier, 'name': row['name'], **json.loads(row['grants'])}


def revoke(identifier):
    with database() as db:
        if not db.execute('SELECT id FROM credentials WHERE id=?', (identifier,)).fetchone():
            raise ValueError('Credential not found')
        db.execute('UPDATE credentials SET revoked=COALESCE(revoked,?) WHERE id=?', (time.time(), identifier))
        db.execute("UPDATE jobs SET state='cancel_requested',updated=? WHERE principal=? AND state IN ('queued','running')",
                   (time.time(), identifier))
        _audit(db, 'owner', 'credential.revoke', identifier)
    return {'revoked': True}


def resolve_target(target, networks):
    """Validate every answer, then pin active probes to a validated IP."""
    if not isinstance(target, str) or not re.fullmatch(r'[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}', target):
        raise ValueError('Enter a hostname or IP address')
    try:
        addresses = {ipaddress.ip_address(target)}
    except ValueError:
        addresses = {ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(target, None, type=socket.SOCK_STREAM)}
    allowed = [ipaddress.ip_network(network) for network in networks]
    if not addresses or any(address.is_loopback or address.is_link_local or address.is_multicast
                            or address.is_unspecified or getattr(address, 'ipv4_mapped', None)
                            or not any(address in network for network in allowed) for address in addresses):
        raise PermissionError('Target resolves outside granted networks or to a protected address')
    return str(sorted(addresses, key=lambda address: (address.version, int(address)))[0])


def authorize_path(principal, method, path):
    """Default deny: new legacy/admin routes cannot accidentally gain machine access."""
    if principal['kind'] != 'integration':
        return
    path = path.rstrip('/')
    required = None
    if method in ('GET', 'HEAD'):
        if path in ('/health', '/console', '/health/history', '/capabilities', '/time'):
            required = 'health:read'
        elif path in ('/results', '/results/export'):
            required = 'results:read'
        elif re.fullmatch(r'/results/artifacts/[0-9a-f]{32}', path):
            required = 'artifacts:read'
        elif path in ('/openapi.json', '/integrations/self', '/integrations/jobs') or re.fullmatch(r'/integrations/jobs/[0-9a-f]{32}', path):
            return  # Each job handler additionally checks ownership.
    elif method == 'POST' and path == '/integrations/jobs':
        return  # Typed request checks its specific run grant.
    elif method == 'DELETE' and re.fullmatch(r'/integrations/jobs/[0-9a-f]{32}', path):
        return
    if path == '/radius' or path.startswith('/radius/'):
        required = None
        reads = (r'/radius', r'/radius/(?:capabilities|interfaces|certificates|tests|tests/custom|reports|metering|preferences|source)',
                 r'/radius/reports/[0-9a-f]{32}', r'/radius/(?:freeradius|cfreeradius)/(?:configuration|settings|logs)',
                 r'/radius/read/(?:stats(?:/detail|/clients|/workers)?|listeners|servers|modules|accounting/(?:sessions|events|auth-events)|radsec/connections|parity)')
        writes = (r'/radius/certificates/(?:generate|regenerate-all|import)', r'/radius/users/[^/]+/certificate',
                  r'/radius/(?:freeradius|cfreeradius)/settings', r'/radius/(?:freeradius|cfreeradius)/(?:users|clients)/[^/]+',
                  r'/radius/tests/custom/[^/]+', r'/radius/reports/delete')
        if method in ('GET', 'HEAD') and any(re.fullmatch(pattern, path) for pattern in reads):
            required = 'radius:read'
        elif method == 'GET' and re.fullmatch(r'/radius/exports/[0-9a-f]{32}', path):
            required = 'radius:secrets' if 'radius:secrets' in principal['scopes'] else 'radius:read'
        elif method in ('POST','PUT') and (path in ('/radius/run', '/radius/management-api') or re.fullmatch(r'/radius/sessions/[^/]+/action', path)):
            required = 'radius:control'
        elif method == 'POST' and path in ('/radius/runs', '/radius/captures', '/radius/tests/validate'):
            required = 'radius:test'
        elif (method == 'POST' and path == '/radius/inputs') or (method == 'DELETE' and re.fullmatch(r'/radius/inputs/[0-9a-f]{32}',path)):
            required = 'radius:secrets'
        elif method == 'GET' and re.fullmatch(r'/radius/reports/[0-9a-f]{32}/frames/[0-9]+',path):
            required = 'artifacts:read'
        elif method == 'POST' and path == '/radius/profiles':
            required = 'radius:secrets'
        elif method == 'POST' and path == '/radius/certificates/export':
            required = 'radius:secrets' if 'radius:secrets' in principal['scopes'] else 'radius:read'
        elif method in ('POST','PUT','DELETE') and any(re.fullmatch(pattern, path) for pattern in writes):
            required = 'radius:write'
        elif method == 'DELETE' and re.fullmatch(r'/radius/certificates/[^/]+', path):
            required = 'radius:write'
        elif method == 'POST' and path == '/radius/reports/bundle':
            required = 'radius:read'
    if required is None or required not in principal['scopes']:
        raise PermissionError('This integration does not have permission for this operation')


def validate_job(principal, spec):
    kind = spec['kind']
    if kind.startswith('radius-'):
        import wc_radius_jobs
        return wc_radius_jobs.validate(principal, spec)
    scope = {'scanner': 'scan:run', 'capture': 'capture:run', 'ping': 'network:run',
             'trace': 'network:run', 'dns': 'network:run'}.get(kind)
    if scope is None:
        raise ValueError('Unsupported automated test')
    if principal['kind'] == 'integration':
        if scope not in principal['scopes']:
            raise PermissionError('Test permission has not been granted')
        if spec['seconds'] > principal['max_seconds']:
            raise PermissionError('Test exceeds the granted time limit')
        if kind in ('scanner', 'capture') and spec.get('interface') not in principal['interfaces']:
            raise PermissionError('Interface has not been granted')
        if kind in ('ping', 'trace', 'dns'):
            return resolve_target(spec.get('target'), principal['networks'])
    elif kind in ('ping', 'trace', 'dns'):
        return resolve_target(spec.get('target'), ['0.0.0.0/0', '::/0'])
    return None

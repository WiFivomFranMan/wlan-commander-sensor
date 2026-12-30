"""Private, caller-bound RADIUS inputs. Secrets never enter job/result JSON."""
import json
import os
from pathlib import Path
import re
import secrets
import time

import wc_radius
from wc_identity import atomic


def directory():
    path = wc_radius.DATA / 'private-inputs'
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def create(value, principal):
    if principal['kind'] == 'integration' and 'radius:secrets' not in principal['scopes']:
        raise PermissionError('Private RADIUS inputs require radius:secrets')
    if set(value) - {'shared_secret', 'tls_keylog', 'attributes', 'username', 'password', 'method', 'ca_pem', 'inner_method'}:
        raise ValueError('Unsupported private input')
    if len(json.dumps(value).encode()) > 1024*1024:
        raise ValueError('Private inputs must be at most 1 MiB')
    for key, text in value.items():
        if not isinstance(text, str) or '\0' in text:
            raise ValueError('Private inputs must be text without NUL')
        if key in ('shared_secret', 'username', 'password') and (len(text) > 128 or any(ord(c) < 32 for c in text)):
            raise ValueError('Invalid private credential')
    if value.get('method', 'ttls') not in ('tls', 'ttls', 'peap'):
        raise ValueError('Choose TLS, TTLS or PEAP')
    if value.get('inner_method', 'mschapv2') not in ('pap', 'mschapv2', 'gtc'):
        raise ValueError('Unsupported inner method')
    keylog = value.get('tls_keylog', '')
    if keylog and any(not re.fullmatch(r'[A-Z0-9_]+ [0-9A-Fa-f]+ [0-9A-Fa-f]+', line.strip())
                      for line in keylog.splitlines() if line.strip() and not line.lstrip().startswith('#')):
        raise ValueError('Supply an NSS/OpenSSL TLS key log')
    root = directory()
    for p in root.glob('*.json'):
        if p.stat().st_mtime < time.time()-172800:
            p.unlink(missing_ok=True)
    if len(list(root.glob('*.json'))) >= 100:
        raise ValueError('Too many private inputs; remove unused handles')
    identifier = secrets.token_hex(16)
    atomic(root / (identifier+'.json'), json.dumps({'principal':principal.get('id','owner'), 'created':time.time(), 'value':value}))
    (root / (identifier+'.json')).chmod(0o600)
    return {'id':identifier, 'expires_in':172800}


def read(identifier, principal):
    if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier):
        raise ValueError('Private input unavailable')
    path = directory() / (identifier+'.json')
    if path.is_symlink() or not path.is_file():
        raise ValueError('Private input unavailable')
    value = json.loads(path.read_text())
    if value['principal'] != principal.get('id','owner') or value['created'] < time.time()-172800:
        raise PermissionError('Private input unavailable to this caller')
    if principal['kind'] == 'integration' and 'radius:secrets' not in principal['scopes']:
        raise PermissionError('Private RADIUS inputs require radius:secrets')
    return value['value']


def delete(identifier, principal):
    read(identifier, principal)
    import wc_integrations
    with wc_integrations.database() as db:
        active=db.execute("SELECT spec FROM jobs WHERE state IN ('queued','running','cancel_requested')").fetchall()
    if any(json.loads(row[0]).get('input_id')==identifier for row in active):
        raise ValueError('An active run still uses this private input; stop it first')
    (directory() / (identifier+'.json')).unlink(missing_ok=True)

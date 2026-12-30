"""Typed, durable RADIUS clients/users; keep administrator text outside our block."""
import fcntl
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import time

import wc_radius
from wc_identity import atomic

START = '# BEGIN WLAN Commander managed entries\n'
END = '# END WLAN Commander managed entries\n'
BACKUPS = 5        # earlier configurations kept, passwords included: an owner's deleted user does not stay for good


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.@-]{1,64}', value):
        raise ValueError('Name must contain 1–64 letters, numbers, dots, @, underscores or hyphens')
    return value


def secret(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(
        ord(c) < 33 or ord(c) > 126 or c in '"\\${}#' for c in value):
        raise ValueError('RADIUS credential must be 1–128 printable characters without whitespace, quotes, backslash, $, braces or #')
    return value


def model(engine):
    if engine not in wc_radius.ENGINES:
        raise ValueError('Unknown RADIUS engine')
    path = wc_radius.DATA / engine / 'commander.json'
    return json.loads(path.read_text()) if path.exists() else {'clients': {}, 'users': {}}


def listing(engine):
    value = model(engine)
    return {'engine': engine,
            'clients': [{'name': key, 'address': item['address'], 'secret_set': True} for key, item in value['clients'].items()],
            'users': [{'name': key, 'password_set': bool(item.get('password')), 'method': item.get('method', 'pap'),
                       'reply_attributes': item.get('reply_attributes', {})} for key, item in value['users'].items()],
            'managed_entries_only': True}


def block(old, generated):
    if START in old or END in old:
        if old.count(START) != 1 or old.count(END) != 1 or old.index(START) > old.index(END):
            raise ValueError('Managed configuration markers are damaged; no files were changed')
        old = old[:old.index(START)] + old[old.index(END) + len(END):]
    # Prepend users so a preexisting DEFAULT Reject does not hide them.
    return START + generated + END + old


def render(engine, value):
    base = wc_radius.DATA / engine
    clients = base / 'clients.conf'
    users = base / ('users' if engine == 'cfreeradius' else 'mods-config/files/authorize')
    client_text = ''.join('client wc_' + name(key) + ' {\n    ipaddr = ' + str(ipaddress.ip_network(item['address'], strict=False)) +
                          '\n    secret = "' + secret(item['secret']) + '"\n}\n' for key, item in value['clients'].items())
    entries = []
    for key, item in value['users'].items():
        method = item.get('method', 'pap')
        # EAP-TLS is authorized by the verified client identity in the TLS policy.
        if method == 'tls':
            continue  # TLS identities are authorized by wc-check-tls, never password files.
        else:
            check = 'Cleartext-Password := "' + secret(item['password']) + '"'
        replies = []
        attrs = item.get('reply_attributes', {})
        replies += ['Class += "' + attribute_text(v) + '"' for v in attrs.get('class', [])]
        if attrs.get('cui'):
            replies.append('Chargeable-User-Identity := "' + attribute_text(attrs['cui']) + '"')
        if attrs.get('vlan_id') is not None:
            replies += ['Tunnel-Type := VLAN', 'Tunnel-Medium-Type := IEEE-802',
                        'Tunnel-Private-Group-Id := "' + str(attrs['vlan_id']) + '"']
        # CfreeRADIUS takes quotes as part of the name, and then refuses the user. DEFAULT means everybody.
        shown = name(key) if engine == 'cfreeradius' and key != 'DEFAULT' else '"' + name(key) + '"'
        entries.append(shown + ' ' + check + ('\n    ' + ',\n    '.join(replies) if replies else '') + '\n\n')
    user_text = ''.join(entries)
    return {clients: block(clients.read_text(), client_text), users: block(users.read_text(), user_text)}


def update(engine, kind, identifier, value=None):
    name(identifier)
    if kind not in ('clients', 'users'):
        raise ValueError('Unknown RADIUS setting')
    from wc_identity import read_state
    if read_state().get('mode') != 'configured':
        raise ValueError('Claim this sensor before configuring RADIUS')
    if engine == 'cfreeradius':
        wc_radius.initialize()
    elif engine == 'freeradius':
        wc_radius.initialize_fallback()
    else:
        raise ValueError('Unknown RADIUS engine')
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = wc_radius.status()
        if status['conflict']:
            raise ValueError('Resolve the active-engine conflict before editing configuration')
        # The pinned CfreeRADIUS binary has no isolated config-check CLI. Do not
        # edit a running engine until that parser preflight is available.
        if engine == 'cfreeradius' and status[engine]['active']:
            raise ValueError('CfreeRADIUS is running. Stop it under RADIUS, Overview, make the change, then start it again.')
        data = model(engine)
        if value is not None and identifier not in data[kind] and len(data[kind]) >= 1000:
            raise ValueError('At most 1000 managed entries per kind are supported')
        if value is None:
            if identifier not in data[kind]:
                raise ValueError('Managed entry not found')
            del data[kind][identifier]
        elif kind == 'clients':
            if set(value) != {'address', 'secret'}:
                raise ValueError('Client requires an address and secret')
            try:
                network = ipaddress.ip_network(value['address'], strict=False)
            except ValueError:
                raise ValueError('Enter an IPv4 address or subnet, such as 192.0.2.10 or 192.0.2.0/24.') from None
            if network.version != 4 or network.prefixlen == 0:
                raise ValueError('Use a specific IPv4 host or subnet; any-client ranges are refused')
            data[kind][identifier] = {'address': str(network), 'secret': secret(value['secret'])}
        else:
            previous = data[kind].get(identifier, {})
            if set(value) - {'password', 'method', 'reply_attributes'}:
                raise ValueError('Unsupported user settings')
            method = value.get('method', previous.get('method', 'pap'))
            provider = next(p for p in wc_radius.capabilities() if p['id'] == engine)
            if method not in provider['methods']:
                raise ValueError('This authentication method is not verified for the selected engine')
            password = value.get('password')
            password = previous.get('password') if password is None else secret(password)
            if method != 'tls' and not password:
                raise ValueError('Password authentication requires a password')
            attrs = reply_attributes(value.get('reply_attributes', previous.get('reply_attributes', {})))
            if attrs and engine != 'freeradius':
                raise ValueError('Reply attributes require FreeRADIUS')
            data[kind][identifier] = {'password': password if method != 'tls' else None,
                                     'method': method, 'reply_attributes': attrs}
        changes = render(engine, data)
        if engine == 'freeradius':
            import wc_radius_settings
            settings = wc_radius_settings.configured(engine)
            if (wc_radius.DATA / engine / 'commander-settings.json').exists():
                changes.update(wc_radius_settings.render(settings, data))
        model_path = wc_radius.DATA / engine / 'commander.json'
        changes[model_path] = json.dumps(data, sort_keys=True) + '\n'
        commit(engine, changes, status[engine]['active'])
    return listing(engine)


def attribute_text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 253 or any(
            ord(c) < 32 or ord(c) > 126 or c in '\"\\${}#' for c in value):
        raise ValueError('Use 1–253 printable attribute characters without configuration syntax')
    return value


def reply_attributes(value):
    if not isinstance(value, dict) or set(value) - {'class', 'cui', 'vlan_id'}:
        raise ValueError('Unsupported reply attributes')
    result = {}
    classes = value.get('class', [])
    if not isinstance(classes, list) or len(classes) > 16:
        raise ValueError('Use at most 16 Class values')
    if classes:
        result['class'] = [attribute_text(v) for v in classes]
    if value.get('cui'):
        result['cui'] = attribute_text(value['cui'])
    vlan = value.get('vlan_id')
    if vlan is not None:
        if type(vlan) is not int or not 1 <= vlan <= 4094:
            raise ValueError('VLAN must be 1–4094')
        result['vlan_id'] = vlan
    return result


def commit(engine, changes, active=False):
    """Caller holds .control.lock; back up and restore complete file/link state."""
    import grp
    import os
    backup = {}
    backup_dir = wc_radius.DATA / 'backups' / str(time.time_ns())
    backup_dir.mkdir(parents=True, mode=0o700)
    for i, path in enumerate(changes):
        path = Path(path)
        backup[path] = ('link', os.readlink(path)) if path.is_symlink() else (('file', path.read_bytes()) if path.exists() else ('missing', None))
        kind, content = backup[path]
        if kind != 'missing':
            atomic(backup_dir / (str(i) + ('.link' if kind == 'link' else '.conf')),
                   content if isinstance(content, str) else content.decode())
    atomic(backup_dir / 'manifest.json', json.dumps([
        {'path':str(path.relative_to(wc_radius.DATA)), 'kind':kind,
         'backup':str(i) + ('.link' if kind == 'link' else '.conf') if kind != 'missing' else None}
        for i,(path,(kind,_)) in enumerate(backup.items())], indent=2))
    def write(path, text):
        if text is None:
            path.unlink(missing_ok=True)
            return
        atomic(path, text, mode=0o600 if path.suffix == '.json' else 0o640)
        if engine == 'freeradius' and path.suffix != '.json':
            os.chown(path, -1, grp.getgrnam('freerad').gr_gid)
    try:
        for path, text in changes.items():
            write(path, text)
        if engine == 'freeradius':
            subprocess.run(['/usr/sbin/freeradius', '-Cx', '-lstdout'], capture_output=True, check=True, timeout=30)
            if active:
                import wc_time
                from contextlib import nullcontext
                with wc_time.readiness_lease() if wc_radius.requires_time(engine) else nullcontext():
                    subprocess.run(['systemctl', 'restart', wc_radius.ENGINES[engine][1]], check=True, timeout=25)
    except BaseException:
        for path, (kind, original) in backup.items():
            path.unlink(missing_ok=True)
            if kind == 'link':
                path.symlink_to(original)
            elif kind == 'file':
                write(path, original.decode())
        if active:
            subprocess.run(['systemctl', 'restart', wc_radius.ENGINES[engine][1]], check=True, timeout=25)
        raise
    import shutil
    for path in sorted((p for p in backup_dir.parent.iterdir() if p.name.isdecimal()), key=lambda p: int(p.name))[:-BACKUPS]:
        shutil.rmtree(path)

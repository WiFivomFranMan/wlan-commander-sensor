"""Private persistent RADIUS baseline and Commander engine inventory."""
import fcntl
import grp
import json
import os
from pathlib import Path
import secrets
import re
import shutil
import subprocess
import sys
import tempfile

DATA = Path('/data/settings/radius')
FREERADIUS_TEMPLATE = Path('/usr/share/wc-unified/defaults/freeradius')

# Only this exact baseline is eligible for automatic accounting migration.
LEGACY_SITE = ('server default {\n'
               '    listen {\n        type = auth\n        ipaddr = *\n        port = 1812\n    }\n'
               '    authorize {\n        files\n    }\n'
               '    authenticate {\n        files\n    }\n'
               '}\n')
ACCOUNTING_SITE = LEGACY_SITE[:-2] + (
    '    listen {\n        type = acct\n        ipaddr = *\n        port = 1813\n    }\n' +
    ''.join('    accounting ' + event + ' {\n        sql\n    }\n' for event in
            ('Start', 'Stop', 'Interim-Update', 'Accounting-On', 'Accounting-Off')) + '}\n')


# New engines register their service, initializer, validator and tested features.
# Keep ENGINES' tuple shape for the clock consumer and older native clients.
PROVIDERS = {
    'cfreeradius': {'label':'CfreeRADIUS','binary':'/usr/local/sbin/cfreeradius','unit':'cfreeradius.service',
                   'initialize':'initialize','methods':['pap'],'validation':None,
                   'features':{'users':True,'clients':True,'eap':False,'reply_attributes':False,'certificates':False,'profiles':False,'accounting_api':True,'radsec':True,'proxy':False}},
    'freeradius': {'label':'FreeRADIUS','binary':'/usr/sbin/freeradius','unit':'freeradius.service',
                  'initialize':'initialize_fallback','methods':['pap','peap','ttls','tls'],
                  'validation':['/usr/sbin/freeradius','-Cx','-lstdout'],
                  'features':{'users':True,'clients':True,'eap':True,'reply_attributes':True,'certificates':True,'profiles':True,'accounting_api':False,'radsec':True,'proxy':True}},
}
ENGINES = {key:(value['binary'],value['unit']) for key,value in PROVIDERS.items()}
DEBUG_DROPIN = Path('/run/systemd/system/freeradius.service.d/60-wc-debug.conf')


def configure_debug():
    path = DATA/'freeradius/debug.json'
    if not path.is_file():
        return
    level = json.loads(path.read_text())['level']
    if type(level) is not int or level not in (0,1,2):
        raise ValueError('Invalid saved FreeRADIUS debug level')
    from wc_identity import atomic
    DEBUG_DROPIN.parent.mkdir(parents=True,exist_ok=True)
    atomic(DEBUG_DROPIN,'[Service]\nExecStart=\nExecStart=/usr/sbin/freeradius -f -lstdout'+(' -'+'x'*level if level else '')+'\n')
    subprocess.run(['systemctl','daemon-reload'],check=True,timeout=20)


def restart(engine, debug_level=None):
    if engine not in ENGINES:
        raise ValueError('Unknown engine')
    with (DATA/'.control.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=status()
        if state['conflict'] or not state[engine]['active']:
            raise ValueError('Start this engine and resolve listener conflicts before restarting')
        if requires_time(engine):
            import wc_time
            wc_time.require_ready()
        if debug_level is not None and (engine!='freeradius' or type(debug_level) is not int or debug_level not in (0,1,2)):
            raise ValueError('FreeRADIUS supports debug levels 0, 1 or 2')
        validation=PROVIDERS[engine]['validation']
        if validation:
            subprocess.run(validation,check=True,capture_output=True,timeout=30)
        path=DATA/'freeradius/debug.json'; before=path.read_text() if path.is_file() else None
        try:
            if debug_level is not None:
                from wc_identity import atomic
                atomic(path,json.dumps({'level':debug_level}))
                configure_debug()
            subprocess.run(['systemctl','restart',ENGINES[engine][1]],check=True,timeout=25)
        except BaseException:
            if debug_level is not None:
                if before is None:
                    path.unlink(missing_ok=True);DEBUG_DROPIN.unlink(missing_ok=True)
                    subprocess.run(['systemctl','daemon-reload'],check=True,timeout=20)
                else:
                    from wc_identity import atomic
                    atomic(path,before);configure_debug()
                subprocess.run(['systemctl','restart',ENGINES[engine][1]],check=True,timeout=25)
            raise
    return status()



def _write_once(path, content, mode=0o640):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'w') as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(mode)


def initialize(base=None):
    """Create only missing files so A/B updates preserve administrator edits."""
    base = Path(base if base is not None else DATA)
    base.mkdir(parents=True, exist_ok=True, mode=0o750)
    with (base / '.init.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = base / 'cfreeradius'
        for directory in ('mods-available', 'mods-enabled', 'sites-available', 'sites-enabled'):
            (config / directory).mkdir(parents=True, exist_ok=True, mode=0o750)
        secret_file = base / 'localhost-secret'
        _write_once(secret_file, secrets.token_hex(32) + '\n', 0o600)
        secret = secret_file.read_text().strip()
        if len(secret) != 64 or any(char not in '0123456789abcdef' for char in secret):
            raise ValueError('invalid persistent RADIUS secret')
        _write_once(config / 'cfreeradius.conf',
                    'worker_threads = 2\nmax_pending = 256\nsecret = ' + secret + '\n'
                    '$INCLUDE clients.conf\n$INCLUDE mods-enabled/\n$INCLUDE sites-enabled/\n'
                    'api {\n    enabled = no\n}\n')
        _write_once(config / 'clients.conf',
                    'client localhost {\n    ipaddr = 127.0.0.1\n    secret = ' + secret + '\n}\n')
        _write_once(config / 'users', '# Add explicit users here. No sample accounts are enabled.\n'
                    'DEFAULT Auth-Type := Reject\n')
        # Up to 2.1.61 the console wrote the names in quotes, and this engine refused every one of those users.
        users = (config / 'users').read_text()
        plain = re.sub(r'(?m)^"(?!DEFAULT")([A-Za-z0-9_.@-]{1,64})"(?= Cleartext-Password )', r'\1', users)
        if plain != users:
            from wc_identity import atomic
            atomic(config / 'users', plain, mode=0o640)
        _write_once(config / 'mods-available/files',
                    'files {\n    filename = /etc/cfreeradius/users\n}\n')
        site = config / 'sites-available/default'
        _write_once(site, ACCOUNTING_SITE)
        if site.read_text() == LEGACY_SITE:
            from wc_identity import atomic
            atomic(config / 'sites-available/default.before-accounting', LEGACY_SITE, mode=0o600)
            atomic(site, ACCOUNTING_SITE, mode=0o640)
        # A customized site/module remains untouched. Fresh/default sites use
        # the vendor SQLite module so its own schema and migrations run.
        if site.read_text() == ACCOUNTING_SITE:
            (config / 'state').mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_once(config / 'mods-available/sql',
                        'sql {\n    driver = sqlite\n'
                        '    database = /data/settings/radius/cfreeradius/state/radacct.sqlite\n'
                        '    pool_min = 1\n    pool_spare = 1\n    max_connections = 2\n}\n')
            link = config / 'mods-enabled/sql'
            if not link.exists() and not link.is_symlink():
                link.symlink_to('../mods-available/sql')
        for directory, name in (('mods', 'files'), ('sites', 'default')):
            link = config / (directory + '-enabled') / name
            if not link.exists() and not link.is_symlink():
                link.symlink_to('../' + directory + '-available/' + name)
        _write_once(base / 'selection.json', json.dumps({'selected': 'cfreeradius'}) + '\n')
        return config


def _allow_group_traverse(path, gid):
    """Give the daemon search access without exposing the settings listing.

    Use an fd so a replaced/symlinked path cannot redirect the ACL update.
    Preserve every existing ACL entry and refuse a mask expansion that would
    activate an administrator's previously masked execute permission.
    """
    import ctypes
    import errno

    acl = ctypes.CDLL('libacl.so.1', use_errno=True)
    acl.acl_get_fd.argtypes = [ctypes.c_int]
    acl.acl_get_fd.restype = ctypes.c_void_p
    acl.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
    acl.acl_to_text.restype = ctypes.c_void_p
    acl.acl_from_text.argtypes = [ctypes.c_char_p]
    acl.acl_from_text.restype = ctypes.c_void_p
    acl.acl_set_fd.argtypes = [ctypes.c_int, ctypes.c_void_p]
    acl.acl_free.argtypes = [ctypes.c_void_p]

    def failure():
        number = ctypes.get_errno() or errno.EINVAL
        return OSError(number, os.strerror(number), str(path))

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    original = rendered = updated = None
    try:
        if os.fstat(fd).st_uid != 0:
            raise ValueError('RADIUS settings parent must be root-owned')
        original = acl.acl_get_fd(fd)
        if not original:
            raise failure()
        rendered = acl.acl_to_text(original, None)
        if not rendered:
            raise failure()
        entries = [line.split()[0].split(':') for line in
                   ctypes.string_at(rendered).decode().splitlines() if line.strip()]
        mask = next((e[2] for e in entries if e[0] == 'mask'), 'rwx')
        target = next((e for e in entries if e[0] == 'group' and e[1] and
                       (int(e[1]) if e[1].isdigit() else grp.getgrnam(e[1]).gr_gid) == gid), None)
        if next(e[2] for e in entries if e[0] == 'other')[2] == 'x':
            return False
        if target is not None and target[2][2] == mask[2] == 'x':
            return False
        if mask[2] != 'x' and any(e[2][2] == 'x' for e in entries
                if e is not target and (e[0] == 'group' or (e[0] == 'user' and e[1]))):
            raise ValueError('Cannot grant RADIUS traversal without activating masked ACL permissions')
        if target is None:
            entries.append(['group', str(gid), '--x'])
        else:
            target[2] = target[2][:2] + 'x'
        mask_entry = next((e for e in entries if e[0] == 'mask'), None)
        if mask_entry is None:
            # A basic ACL's group permissions are its effective mask.
            group_bits = next(e[2] for e in entries if e[:2] == ['group', ''])
            entries.append(['mask', '', group_bits[:2] + 'x'])
        else:
            mask_entry[2] = mask_entry[2][:2] + 'x'
        updated = acl.acl_from_text(('\n'.join(':'.join(e) for e in entries) + '\n').encode())
        if not updated or acl.acl_set_fd(fd, updated) != 0:
            raise failure()
        return True
    finally:
        for pointer in (updated, rendered, original):
            if pointer:
                acl.acl_free(pointer)
        os.close(fd)


def initialize_fallback(base=None, template=None, group='freerad'):
    """Seed an inert FreeRADIUS fallback with no packaged test credentials."""
    base = Path(base if base is not None else DATA)
    template = Path(template if template is not None else FREERADIUS_TEMPLATE)
    if not template.is_dir():
        raise ValueError('FreeRADIUS package template is missing')
    initialize(base)
    destination = base / 'freeradius'
    with (base / '.fallback.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        gid = grp.getgrnam(group).gr_gid if group is not None else None
        if gid is not None:
            if base == DATA:
                _allow_group_traverse(base.parent, gid)
            os.chown(base, -1, gid)
            base.chmod(0o750)
        if destination.exists():
            return destination
        secret = (base / 'localhost-secret').read_text().strip()
        temporary = Path(tempfile.mkdtemp(prefix='.freeradius-', dir=base))
        try:
            shutil.copytree(template, temporary, dirs_exist_ok=True, symlinks=True)
            clients = temporary / 'clients.conf'
            clients.write_text('client localhost {\n    ipaddr = 127.0.0.1\n    secret = ' + secret +
                               '\n}\nclient localhost_ipv6 {\n    ipv6addr = ::1\n    secret = ' + secret + '\n}\n')
            clients.chmod(0o640)
            users = temporary / 'mods-config/files/authorize'
            users.write_text('# Add explicit users before enabling this fallback.\n')
            users.chmod(0o640)
            if gid is not None:
                for path in [temporary, *temporary.rglob('*')]:
                    if not path.is_symlink():
                        os.chown(path, -1, gid)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return destination


def requires_time(engine):
    """Conservative detection of configured EAP/TLS/RadSec; plain PAP stays usable."""
    base = DATA / engine
    if not base.is_dir():
        return False
    try:
        for path in base.rglob('*'):
            if any(part in ('mods-available', 'sites-available', 'state') for part in path.relative_to(base).parts):
                continue
            if path.is_symlink() and path.is_dir():
                return True  # rglob does not traverse an external configuration tree.
            if path.is_file() and path.suffix not in ('.pem', '.key', '.crt', '.sqlite'):
                if path.stat().st_size > 1_048_576:
                    return True
                text = '\n'.join(line.split('#', 1)[0] for line in path.read_text().splitlines())
                for include in re.findall(r'\$INCLUDE\s+(\S+)', text, re.I):
                    target = base / include
                    if not target.resolve().is_relative_to(base.resolve()) or not target.exists():
                        return True
                if re.search(r'\b(?:eap|tls|radsec|certificate_file|certfile|private_key_file)\b', text, re.I):
                    return True
        return False
    except (OSError, UnicodeError):
        return True


def capabilities():
    """Advertise implemented providers only; Radiator awaits the vendor ARM64 package."""
    return [{'id':key,'label':value['label'],'installed':Path(value['binary']).is_file(),
             'methods':value['methods'],'features':value['features'],
             'configuration_check':value['validation'] is not None} for key,value in PROVIDERS.items()]


def status():
    result = {}
    for name, (binary, unit) in ENGINES.items():
        active = subprocess.run(['systemctl', 'is-active', '--quiet', unit],
                                timeout=5).returncode == 0
        result[name] = {'installed': Path(binary).is_file(), 'active': active}
    result['conflict'] = sum(item['active'] for item in result.values()) > 1
    try:
        selection = json.loads((DATA / 'selection.json').read_text())
        selected = selection['selected']
        result['selected'] = selected if selected in ENGINES else None
        result['autostart'] = selection.get('autostart') is True
    except (FileNotFoundError, ValueError, KeyError):
        result['selected'] = None
        result['autostart'] = False
    result['configured'] = (DATA / 'cfreeradius/cfreeradius.conf').is_file()
    result['fallback_configured'] = (DATA / 'freeradius/clients.conf').is_file()
    import wc_time
    clock = wc_time.snapshot()
    result['waiting_for_time'] = bool(result['autostart'] and result['selected'] and
                                      requires_time(result['selected']) and not clock.get('certificate_ready'))
    result['clock_reason'] = clock.get('reason') if result['waiting_for_time'] else None
    result['engines'] = capabilities()
    return result


def set_running(enabled, engine='cfreeradius'):
    if not isinstance(enabled, bool):
        raise ValueError('enabled must be a boolean')
    if engine not in ENGINES:
        raise ValueError('unknown RADIUS engine')
    DATA.mkdir(parents=True, exist_ok=True, mode=0o750)
    with (DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = status()
        others = [name for name in ENGINES if name != engine and state[name]['active']]
        if enabled and state['conflict']:
            raise ValueError('stop one active RADIUS engine before switching')
        if enabled:
            from wc_identity import read_state
            if read_state().get('mode') != 'configured':
                raise ValueError('claim this sensor before starting RADIUS')
            if not state[engine]['installed']:
                raise ValueError(engine + ' binary is not installed')
            provider = PROVIDERS[engine]
            globals()[provider['initialize']]()
            if engine=='freeradius':
                configure_debug()
            if provider['validation']:
                subprocess.run(provider['validation'], check=True, capture_output=True, text=True, timeout=30)
                subprocess.run(['systemctl', 'unmask', provider['unit']], check=True, timeout=20)
            for other in others:
                subprocess.run(['systemctl', 'stop', ENGINES[other][1]], check=True, timeout=20)
            try:
                import wc_time
                if not requires_time(engine) or wc_time.snapshot().get('certificate_ready') is True:
                    subprocess.run(['systemctl', 'start', ENGINES[engine][1]],
                                   check=True, timeout=25)
            except (OSError, subprocess.SubprocessError):
                for other in others:
                    subprocess.run(['systemctl', 'start', ENGINES[other][1]], check=True, timeout=25)
                raise
        else:
            subprocess.run(['systemctl', 'stop', ENGINES[engine][1]],
                           check=True, timeout=20)
        from wc_identity import atomic
        selected = engine if enabled or state['selected'] == engine else state['selected']
        atomic(DATA / 'selection.json',
               json.dumps({'selected': selected, 'autostart': enabled if selected == engine
                           else state['autostart']}) + '\n')
    return status()


def boot():
    try:
        selection = json.loads((DATA / 'selection.json').read_text())
    except (FileNotFoundError, ValueError):
        return
    if selection.get('selected') in ENGINES and selection.get('autostart') is True:
        set_running(True, selection['selected'])


if __name__ == '__main__':
    if sys.argv[1:] == ['init']:
        initialize()
    elif sys.argv[1:] == ['boot']:
        boot()
    elif sys.argv[1:] == ['init-fallback']:
        initialize_fallback()
    else:
        raise SystemExit('usage: wc_radius.py init|boot|init-fallback')

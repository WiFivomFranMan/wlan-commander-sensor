"""Bounded Orb controls; preserve vendor identity and operator intent.

Performance-test holds are durable, independently expiring leases. A watchdog
restores monitoring after a disconnected browser or failed benchmark worker.
Only the vendor service user runs the Orb CLI. No cloud credentials are stored.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from urllib.parse import urlsplit

from wc_identity import atomic

DATA = Path('/data/settings/orb')
# Holds are short benchmark pauses whose expiry is refreshed every 15 s while
# a listener runs; they are runtime state. settings.json keeps the operator's
# choices and an empty holds map for format compatibility.
HOLDS = ('wc-orb', 'holds.json')
ORB_HOME = Path('/home/orb')
ORB_IDENTITY = Path('/data/home/orb')
MAX_HOLD = 900
HOME_SKELETON = {'.bashrc', '.bash_logout', '.profile'}
LINK_HOSTS = {'orb.net', 'www.orb.net', 'app.orb.net', 'my.orb.net'}


def command(*args, timeout=15, check=True):
    return subprocess.run(list(args), capture_output=True, text=True,
                          timeout=timeout, check=check)


def installed():
    return shutil.which('orb') is not None


def active():
    return command('systemctl', 'is-active', '--quiet', 'orb.service', check=False).returncode == 0


def set_aside_torn_settings():
    """A settings file of nothing but NUL bytes or whitespace is a write a power
    cut tore, not a choice. Keep it beside, under
    a name of its own, and fall back to the migration defaults; never delete it."""
    path = DATA / 'settings.json'
    try:
        raw = path.read_bytes()
    except OSError:
        return
    if raw.strip(b'\0 \t\r\n'):
        return
    target, number = path.with_name('settings.json.torn'), 1
    while target.exists():
        target, number = path.with_name(f'settings.json.torn.{number}'), number + 1
    os.replace(path, target)


def settings():
    set_aside_torn_settings()
    if not (DATA / 'settings.json').exists():
        # Migration: do not replace a live or enabled installation's choice.
        enabled = active() or command('systemctl', 'is-enabled', '--quiet',
                                     'orb.service', check=False).returncode == 0
        updates = command('systemctl', 'is-enabled', '--quiet',
                          'orb-update.timer', check=False).returncode == 0
        return {'enabled': enabled, 'updates': updates, 'holds': {}}
    value = json.loads((DATA / 'settings.json').read_text())
    if not isinstance(value, dict) or type(value.get('enabled')) is not bool or not isinstance(value.get('holds'), dict):
        raise ValueError('Invalid Orb settings; existing identity has been preserved')
    try:
        import wc_runtime
        holds = json.loads(wc_runtime.path(*HOLDS).read_text())
        if isinstance(holds, dict):
            value['holds'] = holds
    except (OSError, ValueError):
        pass  # first run after an update: holds still stored in settings.json
    return value


@contextmanager
def locked():
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (DATA / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(value):
    import wc_runtime
    wc_runtime.live_write(wc_runtime.path(*HOLDS), json.dumps(value.get('holds', {}), sort_keys=True))
    text = json.dumps({**value, 'holds': {}}, sort_keys=True) + '\n'
    # Reconciliation runs every 15 s; rewriting identical settings each time
    # was a steady fsync and rename on the storage medium.
    try:
        if (DATA / 'settings.json').read_text() == text:
            return
    except OSError:
        pass
    atomic(DATA / 'settings.json', text)


def cli(action):
    if action not in ('version', 'summary', 'link') or not installed():
        raise ValueError('Orb is not installed or action is unsupported')
    # Version 1.5.5 has no established machine-readable summary contract here.
    result = command('runuser', '-u', 'orb', '--', shutil.which('orb'), action, timeout=12)
    if len(result.stdout.encode()) > 65536:
        raise ValueError('Orb response exceeded the local summary limit')
    return re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', result.stdout).strip()


def status():
    if not installed():
        return {'installed': False, 'active': False, 'enabled': False,
                'state': 'unavailable', 'reason': 'Orb is not installed in this image'}
    value = settings()
    running = active()
    holds = [h for h in value['holds'].values() if h['expires'] > time.time()]
    return {'installed': True, 'active': running, 'enabled': value['enabled'],
            'updates': value.get('updates', False), 'linked': None,
            'state': 'paused' if holds else 'running' if running else 'stopped',
            'pause_reasons': sorted({h['reason'] for h in holds}),
            'identity_persistent': ORB_HOME.is_symlink() and ORB_HOME.resolve() == ORB_IDENTITY.resolve(),
            'link_status_reason': 'Confirm account ownership in the Orb app',
            'cloud_url': 'https://orb.net', 'active_measurement': True}


def identity_ready():
    return ORB_HOME.is_symlink() and ORB_HOME.resolve() == ORB_IDENTITY.resolve() and ORB_IDENTITY.is_dir()


def configure(enabled=None, updates=None):
    from wc_identity import read_state
    if read_state().get('mode') != 'configured' or not installed():
        raise ValueError('Claim this sensor before enabling Orb')
    if not identity_ready():
        raise ValueError('Orb is not ready yet. Restart the sensor, then try again.')
    for flag in (enabled, updates):
        if flag is not None and type(flag) is not bool:
            raise ValueError('Orb settings must be booleans')
    with locked():
        value = settings()
        if enabled is not None:
            value['enabled'] = enabled
        if updates is not None:
            value['updates'] = updates
        # Save intent before changing services; a failed action is recoverable.
        save(value)
        reconcile_locked(value)
    return status()


def reconcile_locked(value):
    for hold in value['holds'].values():
        if hold['reason'] in ('iperf3', 'xfr'):
            unit_active = command('systemctl', 'is-active', '--quiet',
                                  'wc-server-' + hold['reason'] + '.service', check=False).returncode == 0
            if unit_active:
                hold['expires'] = time.time() + MAX_HOLD
            else:
                hold['expires'] = 0
    value['holds'] = {key: hold for key, hold in value['holds'].items()
                      if hold['expires'] > time.time()}
    # Reconciliation runs every 15 seconds and the units are nearly always
    # already right: read both states in one call and act only on a
    # difference. An unreadable state is acted on, as before.
    state = unit_states('orb.service', 'orb-update.timer')
    run = value['enabled'] and not value['holds']
    if state.get('orb.service', {}).get('ActiveState') != ('active' if run else 'inactive'):
        command('systemctl', 'start' if run else 'stop', 'orb.service')
    # Prevent the vendor updater restarting Orb during a benchmark hold.
    # Timer enablement changes only install symlinks, not unit definitions;
    # avoid reloading PID 1 each time.
    timer = state.get('orb-update.timer', {})
    if timer.get('UnitFileState') != ('enabled' if value.get('updates') else 'disabled'):
        command('systemctl', '--no-reload', 'enable' if value.get('updates') else 'disable', 'orb-update.timer')
    run = value.get('updates') and not value['holds']
    if timer.get('ActiveState') != ('active' if run else 'inactive'):
        command('systemctl', 'start' if run else 'stop', 'orb-update.timer')
    save(value)


def reconcile():
    if installed():
        with locked():
            reconcile_locked(settings())


def unit_states(*units):
    """ActiveState and UnitFileState per unit; {} for anything unreadable."""
    result = command('systemctl', 'show', '--property=Id,ActiveState,UnitFileState', '--', *units, check=False)
    states = {}
    for block in result.stdout.split('\n\n') if result.returncode == 0 else ():
        fields = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if fields.get('Id') in units:
            states[fields['Id']] = fields
    return states


def hold(reason, seconds=MAX_HOLD):
    if not installed():
        return None
    if not identity_ready():
        raise ValueError('Orb is not ready yet. Restart the sensor, then try again.')
    if reason not in ('browser-speed', 'iperf3', 'xfr', 'operator') or type(seconds) is not int or not 1 <= seconds <= MAX_HOLD:
        raise ValueError('Invalid Orb pause request')
    with locked():
        value = settings()
        token = secrets.token_hex(16)
        value['holds'][token] = {'reason': reason, 'expires': time.time() + seconds}
        save(value)
        reconcile_locked(value)
    return token


def release(token):
    if token is None or not installed():
        return
    if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Invalid monitoring hold')
    with locked():
        value = settings()
        value['holds'].pop(token, None)
        reconcile_locked(value)


def link():
    if not status()['active']:
        raise ValueError('Enable Orb before linking it to your account')
    text = cli('link')
    for candidate in re.findall(r'https://[^\s<>"\x00-\x20]+', text):
        candidate = candidate.rstrip(').,')
        parsed = urlsplit(candidate)
        if parsed.hostname in LINK_HOSTS and not parsed.username and parsed.port in (None, 443):
            return {'url': candidate, 'external': True}
    raise ValueError('Orb did not return a recognized linking URL; use the Orb app on this LAN')


def migrate_previous_slot():
    """First OTA into this runtime: read old Orb state without altering recovery.

    The root factory policy disables Orb, so service enablement must come from
    the preceding slot when upgrading an older linked installation.
    """
    if ORB_IDENTITY.exists() or (DATA / 'settings.json').exists():
        return
    import wc_ab
    try:
        state = wc_ab.device_state()
    except (OSError, ValueError):
        return  # Not a verified A/B device; never guess a block-device path.
    if not wc_ab.inactive_root_ready(state):
        return  # A fresh unit's slot B is still being prepared: nothing to migrate.
    with wc_ab.mounted(state['inactive_root'], 'ext4') as old:
        home = old / 'home/orb'
        if not home.is_dir() or home.is_symlink() or not any(p.name not in HOME_SKELETON for p in home.iterdir()):
            return
        ORB_IDENTITY.parent.mkdir(parents=True, exist_ok=True)
        temporary = ORB_IDENTITY.with_name('.orb-migrating')
        if temporary.exists():
            raise ValueError('An incomplete Orb migration exists; identities were preserved')
        shutil.copytree(home, temporary, symlinks=True)
        shutil.chown(temporary, user='orb', group='orb')
        for path in temporary.rglob('*'):
            if not path.is_symlink():
                shutil.chown(path, user='orb', group='orb')
        os.replace(temporary, ORB_IDENTITY)
        save({'enabled': (old / 'etc/systemd/system/multi-user.target.wants/orb.service').is_symlink(),
              'updates': (old / 'etc/systemd/system/timers.target.wants/orb-update.timer').is_symlink(), 'holds': {}})


def boot():
    if not installed():
        return
    with locked():
        migrate_previous_slot()
        value = settings()
        save(value)
        # Old holds cannot own a test after a cold boot.
        value['holds'] = {}
        home, target = ORB_HOME, ORB_IDENTITY
        if home.is_symlink():
            if home.resolve() != target.resolve():
                raise ValueError('Unexpected Orb home symlink; no identity was modified')
        else:
            # Snapshot vendor state only after it has stopped writing its home.
            command('systemctl', 'stop', 'orb.service', 'orb-update.timer')
            if target.exists() and home.exists() and any(p.name not in HOME_SKELETON for p in home.iterdir()):
                raise ValueError('Two Orb identities found; refusing automatic replacement')
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                if home.exists():
                    shutil.copytree(home, target, copy_function=shutil.copy2, symlinks=True)
                    shutil.chown(target, user='orb', group='orb')
                    for path in target.rglob('*'):
                        if not path.is_symlink():
                            shutil.chown(path, user='orb', group='orb')
                else:
                    target.mkdir(mode=0o700)
                    shutil.chown(target, user='orb', group='orb')
            if home.exists():
                # Retain the prior identity for diagnosis; never delete it. An
                # earlier boot (or an update that carried its backup) may have
                # left one already: a home of only the image's skeleton is not an
                # identity and makes way for the link; real data gets its own name.
                backup = home.with_name('orb.before-commander')
                if not backup.exists() and not backup.is_symlink():
                    home.rename(backup)
                elif all(p.name in HOME_SKELETON and p.is_file() and not p.is_symlink() for p in home.iterdir()):
                    shutil.rmtree(home)
                else:
                    number = 1
                    while home.with_name(f'orb.before-commander.{number}').exists():
                        number += 1
                    home.rename(home.with_name(f'orb.before-commander.{number}'))
            home.symlink_to(target)
        reconcile_locked(value)


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['boot']:
        boot()
    elif sys.argv[1:] == ['reconcile']:
        reconcile()

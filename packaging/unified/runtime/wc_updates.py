"""Updates started in the web console.

wc-update does all the work and keeps its own state. This starts one step of it in a unit of its
own, so that a closed page, an ended session or a restarted web service cannot stop it half-way,
and gives the page one answer. The unit's name is the lock: a second browser cannot start a second
step, and a step that dies in any way leaves nothing behind that has to be cleared.
"""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Literal

import wc_parts
import wc_resources
import wc_runtime

CLI = '/usr/local/sbin/wc-update'
UNIT = 'wc-console-update.service'
STATE = Path('/data/wlan-commander/update')
STEPS = ('check', 'prepare', 'preflight', 'install')
LONGEST = '6h'                  # a slow download; everything else has its own, shorter limit
RESTART_SECONDS = 300           # after `installing`: a sensor that is still here did not restart
OWN_LEASE = 'Commander system update'
PASSING = 'radio-readiness'     # ends by itself, a minute after the start
BOOT = Path('/proc/sys/kernel/random/boot_id')
_starting = threading.Lock()


def _load(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _record():
    return wc_runtime.path('wc-console-update', 'step.json')


def report(**value):
    wc_runtime.live_write(_record(), json.dumps(value) + '\n')


def active():
    try:
        result = subprocess.run(['systemctl', 'is-active', UNIT], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return True             # a sensor this busy is most likely busy with the update
    return result.stdout.strip() in ('active', 'activating', 'deactivating', 'reloading')


def updater_works():
    """Whether anybody prepares or installs an update now, also over SSH: wc-update's own lock."""
    try:
        with open(wc_runtime.path('wlan-commander', 'update-update.lock')) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def prepared():
    """The version in the other system, ready to start; None without one."""
    staged = _load(STATE / 'staged.json')
    return staged.get('version') if staged.get('tier') == 'image' and staged.get('flashed') else None


def on_trial():
    """wc-update's record, from the restart into a new version until it is kept or given up; else None.

    wc-update writes its record before the restart. While the start that wrote it lasts, the
    restart did not happen: a helper that hung left the page saying "Leave it switched on" for ever.
    """
    pending = _load(STATE / 'pending-tryboot.json')
    if not pending or pending.get('refused'):
        return None
    try:
        same = pending.get('boot_id', '') == BOOT.read_text().strip()
    except OSError:
        same = False
    return None if same else pending


def jobs():
    """Who holds a radio, a port or the sensor itself, in the words the owner started it with."""
    try:
        leases = wc_resources.call({'op': 'status'})
    except (OSError, ValueError):
        return []
    return sorted({lease['owner'] for lease in leases if lease['owner'] != OWN_LEASE and lease.get('job') != PASSING})


def step():
    """The last step that a browser started, with what came of it."""
    value = _load(_record())
    if not value:
        return None
    value['running'] = not value.pop('finished', False) and active()
    if not value['running'] and 'kind' not in value:
        value = {**_load(_record()), 'running': False}      # it may have finished between the two looks
        if not value.pop('finished', False):
            value['kind'] = 'interrupted'
    return value


def held(latest):
    """What the last preparation of this version could not take along, and what the owner chose."""
    import wc_userlayer
    found = wc_userlayer.current_report()
    if found.get('state') != 'blocked' or not latest or found.get('version') != latest:
        return None
    return {'version': found['version'], 'artifact_sha256': found.get('artifact_sha256'), 'dropped': found.get('dropped', []),
            'conflicts': [{k: c.get(k) for k in ('id', 'item', 'reason', 'choices')} for c in found.get('conflicts', [])]}


def current():
    """wc-update's state, without what a dead writer left in it."""
    import wc_console
    value, raw = wc_console.updates(), _load(wc_console.UPDATE)
    age = time.monotonic() - (raw.get('updated_uptime_ms') or 0) / 1000
    working = updater_works()
    if not working and (value.get('state') in ('verifying', 'staging') or (
            value.get('state') == 'installing' and raw.get('reason_kind') != 'keeping_apps' and age > RESTART_SECONDS)):
        # Whoever wrote this is gone. The page must offer the next step and not wait for it.
        value.update(origin='install', reason_kind='no_restart' if value['state'] == 'installing' else 'interrupted',
                     state='failed', progress=None)
    value['working'] = working
    return value


def status():
    """wc-update's state, and the few things about it that its state file cannot know."""
    value, pending = current(), on_trial()
    # `failed` is written once the new version gave up. The state itself is soon replaced by the next check.
    value.update(prepared=prepared(), trial=bool(pending), jobs=jobs(), step=step(),
                 going_back=(pending.get('version') or value.get('installed')) if pending and pending.get('failed') else None,
                 held=held(value.get('latest')))
    return value


def start(name, version=None):
    if name not in STEPS:
        raise ValueError('Unknown update step')
    with _starting:
        if active():
            raise wc_resources.BusyError('An update step that was started here or in another browser is still running.')
        if name != 'check':
            if on_trial() or current().get('state') == 'installing':
                raise wc_resources.BusyError('The last update is still being checked. Wait a few minutes.')
            if updater_works():
                raise wc_resources.BusyError('Another update step is running, for example from the WLAN Commander app. Wait for it to finish.')
        if name == 'prepare' and (running := jobs()):
            # The updater refuses this too, after the download and the check of its signature.
            raise wc_resources.BusyError('Stop this first, then prepare the update: ' + ', '.join(running) + '.')
        if name in ('preflight', 'install') and (not version or prepared() != version):
            raise wc_resources.BusyError('This version is not prepared any more. Look at the page again: it shows what to do next.')
        report(name=name, version=version, started_at_ms=int(time.time() * 1000))
        try:
            subprocess.run(['systemd-run', '--quiet', '--collect', '--service-type=exec', '--unit=' + UNIT,
                            '--setenv=PYTHONPATH=' + str(Path(__file__).parent), '--property=RuntimeMaxSec=' + LONGEST,
                            '--property=TimeoutStopSec=60s', '--property=Nice=10',
                            sys.executable, __file__, name, *([version] if version else [])],
                           check=True, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            report(name=name, version=version, finished=True, kind='not_started')
            raise
    return status()


def follow(line):
    """The stable versions or the betas from now on, and a look at the list. Installs nothing."""
    with _starting:
        if active() or updater_works():
            raise wc_resources.BusyError('Another update step is running. Wait for it to finish, then choose again.')
        if on_trial() or current().get('state') == 'installing':
            raise wc_resources.BusyError('The last update is still being checked. Wait a few minutes.')
        value = updater('line', line)
        if value.get('state') == 'failed' or value.get('line') != line:
            raise OSError('wc-update did not take the choice: %s' % value.get('reason_kind'))
    return start('check')


# --------------------------------------------------------------------------
# in the unit
# --------------------------------------------------------------------------

def updater(*words):
    """One wc-update command: its reply, which is not always what it wrote for everybody."""
    done = subprocess.run([CLI, '--json', *words], stdout=subprocess.PIPE, text=True)
    try:
        value = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        value = None
    if not isinstance(value, dict):
        value = {'state': 'failed', 'reason_kind': 'no_answer', 'reason': 'wc-update ended with %s' % done.returncode}
    print(' '.join(words), '->', value.get('state'), value.get('reason_kind') or '', value.get('reason') or '', flush=True)
    return value


def refused(value):
    return [{'name': c.get('name'), 'detail': c.get('detail')} for c in value.get('checks') or [] if not c.get('ok')]


def spoiled(kind, checks):
    """The updater names a prepared update that is gone or changed among its safety checks. Unlike the others
    nothing the owner stops or connects cures that one, so it gets a kind of its own."""
    others = [c for c in checks if not str(c['name']).startswith('staged ')]
    return ('staged_changed' if len(others) < len(checks) else kind), others


def prepare(pause=time.sleep, again=None):
    if again and prepared() == again:
        updater('discard')
        if prepared():
            return 'busy', []
    if not prepared():
        # The updater looks at the power only before the restart. On a phone's power the owner
        # has to replug the sensor for that, which throws away what was prepared until then.
        power = [c for c in refused(updater('--dry-run', 'install')) if c['name'] == 'power']
        if power:
            updater('check')
            return 'safety_check_failed', power
    while (value := updater('download')).get('state') == 'downloading':
        pause(10)               # its own service fetches it already; a lock says whether it still does
    if value.get('state') == 'downloaded':
        value = updater('stage')
    if value.get('state') in ('verifying', 'staging', 'installing', 'confirming'):
        return 'busy', []
    return value.get('reason_kind') if value.get('state') not in ('ready', 'up_to_date') else None, []


def preflight():
    value = updater('--dry-run', 'install')
    return spoiled(value.get('reason_kind'), refused(value))


def install(version):
    if prepared() != version:
        return 'other_version', []
    value = updater('install')
    return (None, []) if value.get('state') == 'installing' else spoiled(value.get('reason_kind') or 'no_answer', refused(value))


def main():
    name, version = sys.argv[1], (sys.argv[2:] or [None])[0]
    started = {k: v for k, v in _load(_record()).items() if k == 'started_at_ms'}
    kind, checks = 'no_answer', []
    try:
        if name == 'check':
            value = updater('check').get('catalogue') or {}
            kind = None if value.get('ok') else value.get('reason_kind') or 'no_answer'
        elif name == 'prepare':
            kind, checks = prepare(again=version)
        elif name == 'preflight':
            kind, checks = preflight()
        elif name == 'install':
            kind, checks = install(version)
    finally:
        report(name=name, version=version, **started, finished=True, kind=kind, checks=checks)


def register(app, owner, invoke, prefix):
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel, ConfigDict, Field
    import wc_integrations

    class UpdateStep(BaseModel):
        model_config = ConfigDict(extra='forbid')
        version: str | None = Field(default=None, pattern=r'^[0-9A-Za-z][0-9A-Za-z.+~_-]{0,63}$')

    class UpdateLine(BaseModel):
        model_config = ConfigDict(extra='forbid')
        line: Literal['stable', 'beta']

    @app.post(prefix + '/system/update/line', status_code=202)
    def update_line(body: UpdateLine, _=Depends(owner)):
        """Follow the stable versions or the betas, and look at the list again. Installs nothing.
        An update that was prepared for the other line is forgotten. A sensor on a beta stays on it
        until a newer stable version is out."""
        result = invoke(follow, body.line)
        wc_integrations.audit('owner', 'update.line', body.line)
        return result

    @app.post(prefix + '/system/update/{step}', status_code=202)
    def update_step(step: Literal['check', 'prepare', 'preflight', 'install'], body: UpdateStep, _=Depends(owner)):
        """One step of an update. Only `install`, with the prepared version named, restarts the sensor.
        `prepare` with the prepared version named throws that one away and makes it again."""
        if not wc_parts.INSTALL_BUTTON:
            raise HTTPException(404, 'Not Found')
        result = invoke(start, step, body.version)
        if step != 'check':
            wc_integrations.audit('owner', 'update.' + step, body.version or '')
        return result


if __name__ == '__main__':
    main()

"""Pause/resume certificate consumers without losing the operator's desired state.

Future engines (including Radiator) call desired(unit, enabled) from their
owner-only start/stop adapter and use `wc-time ready` as ExecCondition. Only
root writes registrations; no arbitrary unit control is exposed through HTTP.
"""
import json
from pathlib import Path
import re
import subprocess

from wc_time import ROOT, RUNTIME, atomic


def units():
    try:
        value = json.loads((ROOT / 'consumers.json').read_text())
        if not isinstance(value, list) or len(value) > 32 or not all(
                isinstance(unit, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}\.service', unit) for unit in value):
            raise ValueError('Invalid clock consumer registration')
        return set(value)
    except FileNotFoundError:
        return set()


def desired(unit, enabled):
    if type(enabled) is not bool or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}\.service', unit):
        raise ValueError('Invalid clock consumer')
    import fcntl
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / 'consumers.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = units()
        current.add(unit) if enabled else current.discard(unit)
        if len(current) > 32:
            raise ValueError('Too many clock consumers')
        atomic(ROOT / 'consumers.json', sorted(current))


def active(unit, states=None):
    if states is not None and unit in states:
        return states[unit]
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit], capture_output=True, timeout=5).returncode == 0


# The states `systemctl is-active` reports as active (exit 0).
ACTIVE_STATES = {'active', 'reloading', 'refreshing'}


def active_states(units):
    """{unit: active?} from one systemctl call; {} when it cannot be read,
    so active() falls back to asking per unit."""
    units = sorted(units)
    try:
        result = subprocess.run(['systemctl', 'show', '--property=Id,ActiveState', '--', *units],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    states = {}
    for block in result.stdout.split('\n\n') if result.returncode == 0 else ():
        fields = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if fields.get('Id') in units and fields.get('ActiveState'):
            states[fields['Id']] = fields['ActiveState'] in ACTIVE_STATES
    return states


def control(action, unit):
    subprocess.run(['systemctl', action, unit], check=True, capture_output=True, timeout=20)


def radius_units():
    import wc_radius
    try:
        selection = json.loads((wc_radius.DATA / 'selection.json').read_text())
    except (OSError, ValueError):
        return set()
    engine = selection.get('selected')
    if selection.get('autostart') is True and engine in wc_radius.ENGINES and wc_radius.requires_time(engine):
        return {wc_radius.ENGINES[engine][1]}
    return set()


def pause():
    for unit in units() | radius_units():
        if active(unit):
            control('stop', unit)
    # MQTT normally gates itself. Stop it synchronously around a step so an
    # existing TLS session cannot survive a backwards clock discontinuity.
    if active('wc-mqtt.service'):
        atomic(RUNTIME / 'resume-mqtt.json', {'resume': True})
        control('stop', 'wc-mqtt.service')
    if active('wc-certificates.service'):
        control('stop', 'wc-certificates.service')


CERTIFICATE_RETRY_SECONDS = 300


def _retry_allowed():
    """At most one prompt enrollment retry per five minutes.

    reconcile() runs every few seconds. A renewal that exits while its state
    still reads waiting or enrolling must not be restarted on every tick;
    the hourly timer remains the slow path.
    """
    import time
    marker = RUNTIME / 'certificate-retry.json'
    try:
        last = json.loads(marker.read_text())['at']
    except (OSError, ValueError, KeyError, TypeError):
        last = None
    now = time.monotonic()
    if last is not None and 0 <= now - last < CERTIFICATE_RETRY_SECONDS:
        return False
    atomic(marker, {'at': now})
    return True


def reconcile(ready):
    failures = []
    consumers = units() | radius_units()
    # One systemctl call per 5 s tick for every unit read below, instead of
    # one per unit; the decisions are the same.
    states = active_states(consumers | {'wc-certificates.service'})
    for unit in consumers:
        try:
            running = active(unit, states)
            if ready and not running:
                control('start', unit)
            elif not ready and running:
                control('stop', unit)
        except (OSError, subprocess.SubprocessError):
            failures.append(unit + ' could not ' + ('start' if ready else 'stop'))
    resume = RUNTIME / 'resume-mqtt.json'
    if ready and resume.exists():
        try:
            control('start', 'wc-mqtt.service')
            resume.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError):
            failures.append('MQTT could not resume')
    if ready:
        # A failed/waiting enrollment is retried immediately, not an hour later.
        import wc_certificates
        renewal = wc_certificates.ROOT / 'renewal.json'
        try:
            enabled = json.loads((wc_certificates.ROOT / 'acme.json').read_text()).get('enabled') is True
            waiting = enabled and (not renewal.exists() or
                      json.loads(renewal.read_text()).get('state') in ('waiting_for_time', 'enrolling'))
        except (OSError, ValueError):
            waiting = False
        try:
            if waiting and not active('wc-certificates.service', states) and _retry_allowed():
                subprocess.run(['systemctl', 'start', '--no-block', 'wc-certificates.service'],
                               check=True, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            failures.append('Certificate enrollment could not resume')
    else:
        try:
            if active('wc-certificates.service', states):
                control('stop', 'wc-certificates.service')
        except (OSError, subprocess.SubprocessError):
            failures.append('Certificate enrollment could not pause')
    if failures:
        raise ValueError('; '.join(failures))


if __name__ == '__main__':
    import sys
    from wc_time import require_ready
    import wc_radius
    if len(sys.argv) != 3 or sys.argv[1] != 'radius-ready' or sys.argv[2] not in wc_radius.ENGINES:
        raise SystemExit('usage: wc_time_consumers.py radius-ready ENGINE')
    if wc_radius.requires_time(sys.argv[2]):
        try:
            require_ready()
        except ValueError as error:
            print(str(error))
            raise SystemExit(1)

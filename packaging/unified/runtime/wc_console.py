"""Console inventory, optional monitoring and low-cost shared health history."""
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import wc_monitoring
import wc_orb
import wc_results
from wc_identity import atomic

CONFIG = Path('/data/settings/console')
GRAFANA_INI = Path('/data/monitoring/grafana/grafana.ini')
APPS = {
    'kismet': {'name': 'Kismet', 'section': 'wifi', 'binary': '/usr/bin/kismet', 'unit': 'wc-tool-kismet.service', 'path': '/tools/kismet/', 'description': 'Explore networks, clients and alerts', 'upstream': 'https://www.kismetwireless.net/'},
    'grafana': {'name': 'Grafana', 'section': 'device', 'binary': '/opt/wc-monitoring/grafana/bin/grafana', 'unit': 'wc-grafana.service', 'path': '/tools/grafana/', 'description': 'Advanced sensor health dashboards', 'upstream': 'https://grafana.com/'},
    'cockpit': {'name': 'Cockpit', 'section': 'device', 'binary': '/usr/lib/cockpit/cockpit-ws', 'unit': 'cockpit.socket', 'path': '/tools/cockpit/', 'description': 'Privileged system administration · separate login', 'upstream': 'https://cockpit-project.org/'},
    'orb': {'name': 'Orb', 'section': 'network', 'binary': '/usr/bin/orb', 'unit': 'orb.service', 'path': '/#/network/orb', 'description': 'Continuous connection monitoring', 'upstream': 'https://orb.net/'},
    'cfreeradius': {'name': 'CfreeRADIUS', 'section': 'radius', 'binary': '/usr/local/sbin/cfreeradius', 'unit': 'cfreeradius.service', 'path': '/#/radius', 'description': 'Authentication, accounting and RadSec', 'upstream': 'https://github.com/WiFivomFranMan/CfreeRADIUS'},
    'freeradius': {'name': 'FreeRADIUS', 'section': 'radius', 'binary': '/usr/sbin/freeradius', 'unit': 'freeradius.service', 'path': '/#/radius', 'description': 'Alternative RADIUS engine', 'upstream': 'https://freeradius.org/'},
}


def command(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=20)


def apps():
    result = []
    for identifier, spec in APPS.items():
        # The add-on is mounted only while enabled; installed means its bundle is on DATA.
        present = wc_monitoring.installed() if identifier == 'grafana' else Path(spec['binary']).is_file()
        if identifier == 'cockpit' and not present:
            continue    # not in the base image since 2.1.36: kept only where the owner had it on
        running = present and command('systemctl', 'is-active', '--quiet', spec['unit'], check=False).returncode == 0
        reason = None
        configured = True
        if identifier == 'kismet':
            configured = (CONFIG / 'kismet-read-token').is_file()
            if not configured:
                reason = 'Start it under Wi-Fi first; its explorer opens after that'
        elif identifier == 'cockpit':
            configured = (CONFIG / 'cockpit.json').exists()
            reason = 'Separate system authentication required' if configured else 'Enable advanced administration first'
        elif identifier == 'grafana':
            configured = GRAFANA_INI.is_file()
        if not present:
            reason = 'Install the monitoring add-on' if identifier == 'grafana' else 'Not installed in this image'
        result.append({'id': identifier, **spec, 'installed': present, 'active': running,
                       'configured': configured, 'state': 'unavailable' if not present else
                       'running' if running else 'stopped', 'reason': reason,
                       'launch_url': spec['path'] if present and configured and (running or identifier in ('orb', 'cfreeradius', 'freeradius')) else None})
    return result


UPDATE = Path('/run/wlan-commander/update.json')


def updates():
    """The updater's state for the console's Software card; {} before its first report.

    Left out: file paths, and `reason`, which quotes helper programs. reason_kind says the same.
    `message` of an update that did not stay is written for the owner, so it stays.
    """
    try:
        value = json.loads(UPDATE.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    result = {key: value.get(key) for key in ('state', 'origin', 'line', 'installed', 'latest', 'comparison', 'tier', 'reason_kind', 'progress')}
    last, check = value.get('last_update'), value.get('catalogue')
    result['last_update'] = {k: last.get(k) for k in ('version', 'from_version', 'at_ms', 'message')} if isinstance(last, dict) else None
    result['checked_at_ms'] = check.get('checked_at_ms') if isinstance(check, dict) else None
    return result


def snapshot():
    value = {'hostname': socket.gethostname(), 'time': time.time()}
    import wc_time
    value['clock'] = wc_time.snapshot()
    for key, path in [('release', '/etc/wlan-commander-release'), ('board', '/run/wc-board/board'),
                      ('boot_id', '/proc/sys/kernel/random/boot_id')]:
        try:
            text = Path(path).read_text().strip()
            value[key] = dict(line.split('=', 1) for line in text.splitlines() if '=' in line) if key == 'release' else text
        except OSError:
            value[key] = None
    try:
        import shutil
        disk = shutil.disk_usage('/data')
        value['disk'] = {'total': disk.total, 'free': disk.free}
    except OSError:
        value['disk'] = None
    try:
        monitor = json.loads(Path('/run/wlan-commander/thermal.json').read_text())
        value['thermal_monitor'] = {**monitor, 'stale': abs(time.time() * 1000 - monitor.get('sampled_at_ms', 0)) > 15000}
    except (OSError, ValueError):
        value['thermal_monitor'] = None
    try:
        value['memory'] = {k.rstrip(':'): int(v.split()[0]) * 1024 for k, v in
                           (line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines()) if k in ('MemTotal', 'MemAvailable')}
        value['load'] = [float(n) for n in Path('/proc/loadavg').read_text().split()[:3]]
    except (OSError, ValueError):
        value['memory'] = None
        value['load'] = None
    try:
        import wc_storage
        try:
            previous = json.loads((wc_results.ROOT / 'last-alive.previous.json').read_text())
        except (OSError, ValueError):
            previous = None
        value['storage'] = wc_storage.report(previous, (value.get('clock') or {}).get('certificate_ready') is True)
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        value['storage'] = None
    return value


# One hour of 15 s samples for the console's recent history, kept in RAM:
# rewriting a ring on the USB/SD medium every 15 s was most of its wear.
RING = Path('/run/wc-console/health.json')
RING_SIZE = 240
# A small durable breadcrumb for reset triage: the last moment this boot was
# known alive, written every few minutes and once on clean shutdown.
BREADCRUMB_SECONDS = 300


def _lean(sample):
    thermal = sample.get('thermal_monitor') or {}
    return {'created': int(sample['time']),
            'cpu_usage_percent': thermal.get('cpu_usage_percent') if not thermal.get('stale') else None,
            'memory_available_bytes': (sample.get('memory') or {}).get('MemAvailable'),
            'disk_free_bytes': (sample.get('disk') or {}).get('free')}


def history():
    # Lean measurements only; empty after a reboot.
    try:
        rows = json.loads(RING.read_text())
    except (OSError, ValueError):
        return []
    return rows[-RING_SIZE:] if isinstance(rows, list) else []


def _uptime():
    return float(Path('/proc/uptime').read_text().split()[0])


def breadcrumb(sample, reason, uptime=None):
    """Write the last-alive record; keep the previous boot's last one aside."""
    import shutil
    path = wc_results.ROOT / 'last-alive.json'
    record = {'schema': 1, 'reason': reason, 'time': sample.get('time'), 'boot_id': sample.get('boot_id'),
              'uptime_seconds': round(_uptime() if uptime is None else uptime, 1),
              'clock': {k: (sample.get('clock') or {}).get(k) for k in ('certificate_ready', 'estimated_error_seconds')},
              'release': (sample.get('release') or {}).get('WC_VERSION') if isinstance(sample.get('release'), dict) else None,
              'load': sample.get('load'), **{k: v for k, v in _lean(sample).items() if k != 'created'}}
    try:
        import wc_storage
        record['storage_kbytes'] = wc_storage.counters()
        if wc_storage.wc_parts.WRITE_SPEED:
            record['write_speed'] = wc_storage.write_speeds()
    except (ImportError, OSError):
        record['storage_kbytes'] = None
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = None
    if previous and previous.get('boot_id') != record['boot_id']:
        shutil.copyfile(path, path.with_name('last-alive.previous.json'))
    atomic(path, json.dumps(record) + '\n')
    return record


def sample(now=None, uptime=None):
    value = snapshot()
    if now is not None:
        value['time'] = now
    rows = history()
    rows.append(_lean(value))
    atomic(RING, json.dumps(rows[-RING_SIZE:]))
    uptime = _uptime() if uptime is None else uptime
    try:
        last = json.loads((wc_results.ROOT / 'last-alive.json').read_text())
    except (OSError, ValueError):
        last = {}
    if last.get('boot_id') != value.get('boot_id') or uptime - last.get('uptime_seconds', 0) >= BREADCRUMB_SECONDS:
        breadcrumb(value, 'periodic', uptime)
    wc_results.index_files()
    try:
        import wc_storage
        wc_storage.sample()
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        pass  # storage health must never stop the health sampler


def metrics():
    sample = snapshot()
    lines = []
    thermal = sample.get('thermal_monitor') or {}
    if thermal.get('stale'):
        thermal = {}
    for metric, value in [('wc_disk_free_bytes', (sample.get('disk') or {}).get('free')),
                          ('wc_memory_available_bytes', (sample.get('memory') or {}).get('MemAvailable')),
                          ('wc_cpu_usage_percent', thermal.get('cpu_usage_percent'))]:
        if isinstance(value, (float, int)):
            lines.append(metric + ' ' + str(value))
    clock = sample.get('clock') or {}
    lines.append('wc_clock_certificate_ready ' + ('1' if clock.get('certificate_ready') is True else '0'))
    error = clock.get('estimated_error_seconds')
    if isinstance(error, (float, int)):
        lines.append('wc_clock_estimated_error_seconds ' + str(error))
    return '\n'.join(lines) + '\n'


def monitoring_directories(base=None):
    import shutil
    # UMask=0077 requires explicit traversal on the shared parent. Service
    # children remain private and are owned by their individual users.
    parent = Path(base if base is not None else '/data/monitoring')
    parent.mkdir(parents=True, exist_ok=True, mode=0o711)
    parent.chmod(0o711)
    for name, user in [('grafana', 'grafana'), ('prometheus', 'prometheus')]:
        destination = parent / name
        destination.mkdir(exist_ok=True, mode=0o750)
        shutil.chown(destination, user=user, group=user)


def monitoring(enabled, origin, verify=True):
    from wc_identity import read_state
    from urllib.parse import urlsplit
    parsed = urlsplit(origin)
    if type(enabled) is not bool or parsed.scheme != 'https' or not parsed.netloc or any(c in origin for c in '\r\n\0'):
        raise ValueError('Invalid monitoring configuration')
    if read_state().get('mode') != 'configured':
        raise ValueError('Claim this sensor before enabling dashboards')
    if enabled and not wc_monitoring.installed():
        raise ValueError('Install the monitoring add-on first')
    CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
    if enabled:
        import shutil, grp
        if verify:
            wc_monitoring.verify()
        monitoring_directories()
        # Grafana only trusts our private proxy; auto-created users are Viewers.
        atomic(GRAFANA_INI, '[server]\nhttp_addr = 127.0.0.1\nhttp_port = 3000\n'
               'root_url = /tools/grafana/\nserve_from_sub_path = true\n'
               '[paths]\ndata = /data/monitoring/grafana\nlogs = /data/monitoring/grafana/logs\n'
               'provisioning = /opt/wc-monitoring/commander/provisioning\n'
               'bundled_plugins = /opt/wc-monitoring/grafana/data/plugins-bundled\n'
               'plugins = /data/monitoring/grafana/plugins\n'
               '[users]\nallow_sign_up = false\nauto_assign_org_role = Viewer\n'
               '[auth]\ndisable_login_form = true\ndisable_signout_menu = true\n'
               '[auth.basic]\nenabled = false\n[auth.proxy]\nenabled = true\n'
               'header_name = X-WEBAUTH-USER\nwhitelist = 127.0.0.1\nenable_login_token = false\n'
               '[analytics]\nreporting_enabled = false\ncheck_for_updates = false\n'
               '[plugins]\nplugin_admin_enabled = false\npreinstall_disabled = true\npreinstall_auto_update = false\n'
               '[live]\nallowed_origins = https://*\n'
               '[security]\ndisable_initial_admin_creation = true\n', mode=0o640)
        os.chown(GRAFANA_INI, -1, grp.getgrnam('grafana').gr_gid)
        command('systemctl', 'start', 'wc-prometheus.service')
        try:
            command('systemctl', 'start', 'wc-grafana.service')
        except BaseException:
            wc_monitoring.stop()
            raise
    else:
        wc_monitoring.stop()
    atomic(CONFIG / 'monitoring.json', json.dumps({'enabled': enabled, 'origin': origin}) + '\n')
    return {'enabled': enabled}


def dashboards():
    """Add-on state for the console card; reads no bundle bytes."""
    value = wc_monitoring.status()
    try:
        setting = json.loads((CONFIG / 'monitoring.json').read_text())
    except (OSError, ValueError):
        setting = {}
    value['enabled'] = bool(setting.get('enabled'))
    # Dashboards were on with Grafana in the old root; the add-on is not here yet.
    value['restore_required'] = value['enabled'] and not value['installed']
    value['data_kept'] = any((wc_monitoring.MONITORING / name).is_dir() for name in ('grafana', 'prometheus'))
    return value


def remove_dashboards(delete_data):
    result = wc_monitoring.remove(delete_data)
    try:
        setting = json.loads((CONFIG / 'monitoring.json').read_text())
    except (OSError, ValueError):
        setting = None
    if setting and setting.get('enabled'):
        atomic(CONFIG / 'monitoring.json', json.dumps({**setting, 'enabled': False}) + '\n')
    return result


def first_since_start():
    """True once after each start of the sensor: /run is empty then. Marked before anything is done, so a step that
    fails is not done again beside a capture that runs by now; when no mark can be made, nothing is done."""
    try:
        wc_results.RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(wc_results.RUNTIME / 'started', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        return True
    except FileExistsError:
        return False
    except OSError as error:
        print(f'wc-console boot: leftovers of the last start wait for the next one: {error}', file=__import__('sys').stderr, flush=True)
        return False


def boot():
    """Restore the owner's console choices. Every step runs whatever another one
    did; failures are logged as they happen and reported together at the end,
    so the unit (and an update's trial) still sees them."""
    failures = []

    def step(name, function):
        try:
            function()
        except Exception as error:
            failures.append(f'{name}: {error}')
            print(f'wc-console boot: {name} failed: {error}', file=__import__('sys').stderr, flush=True)

    def restore_monitoring():
        path = CONFIG / 'monitoring.json'
        if path.exists():
            value = json.loads(path.read_text())
            # An image update can remove the dashboards' software: earlier images
            # carried Grafana in the root. Keep the setting and the data, and let the
            # card offer the add-on, rather than failing boot. Size check only here;
            # the full hash is read when the owner enables it.
            if value.get('enabled') and wc_monitoring.installed():
                monitoring(True, value['origin'], verify=False)

    def restore_cockpit():
        path = CONFIG / 'cockpit.json'
        if path.exists():
            value = json.loads(path.read_text())
            # The setting outlives the software: an update drops Cockpit when
            # the owner chose to, and boot must not fail over it.
            if value.get('enabled') and Path(APPS['cockpit']['binary']).is_file():
                cockpit(True, value['origin'])

    def leftovers():
        # Saving can take half a minute on a slow card and the web page waits for this unit, so it gets one of its own.
        # A problem here is no reason to take an update back: it is written to the log only.
        try:
            import wc_capture
            if wc_capture.set_aside():
                subprocess.run(['systemd-run', '--quiet', '--collect', '--no-block', '--unit=wc-capture-save', '--property=Nice=10', '--property=IOSchedulingClass=idle',
                                '/usr/bin/python3', str(Path(__file__).resolve()), 'save-captures'], check=True, capture_output=True, timeout=15)
        except Exception as error:
            print(f'wc-console boot: captures that were cut off wait for the next start: {error}', file=__import__('sys').stderr, flush=True)

    # Both take whatever is under way for a leftover of the last start, which is true only once: before the web page starts.
    # This unit can run again later: when a step below fails, the sampler that requires it starts it every 15 seconds.
    if first_since_start():
        leftovers()
        step('results', wc_results.reconcile)
    step('health retirement', wc_results.retire_health)
    step('orb', wc_orb.boot)
    step('dashboards', restore_monitoring)
    step('cockpit', restore_cockpit)
    if failures:
        raise RuntimeError('; '.join(failures))


def cockpit(enabled, origin):
    from wc_identity import read_state
    from urllib.parse import urlsplit
    import configparser
    if type(enabled) is not bool or read_state().get('mode') != 'configured':
        raise ValueError('Claim this sensor before enabling administration')
    parsed = urlsplit(origin)
    if parsed.scheme != 'https' or not parsed.hostname or any(c in origin for c in '\r\n\0'):
        raise ValueError('Invalid administration origin')
    if not Path(APPS['cockpit']['binary']).is_file():
        raise ValueError('Cockpit is not installed')
    if enabled:
        configuration = Path('/etc/cockpit/cockpit.conf')
        text = configparser.ConfigParser()
        if configuration.exists():
            text.read(configuration)
            if not (CONFIG / 'cockpit-before.conf').exists():
                atomic(CONFIG / 'cockpit-before.conf', configuration.read_text())
        if not text.has_section('WebService'):
            text.add_section('WebService')
        text['WebService']['UrlRoot'] = '/tools/cockpit'
        text['WebService']['ProtocolHeader'] = 'X-Forwarded-Proto'
        text['WebService']['AllowUnencrypted'] = 'true'
        import wc_servers, io
        origins = {origin.rstrip('/'), 'https://' + socket.gethostname() + '.local', 'https://198.18.42.1'}
        origins.update('https://' + item['address'] for item in wc_servers.interfaces())
        text['WebService']['Origins'] = ' '.join(sorted(origins))
        stream = io.StringIO(); text.write(stream)
        atomic(configuration, stream.getvalue(), mode=0o644)
        atomic('/etc/systemd/system/cockpit.socket.d/commander.conf',
               '[Socket]\nListenStream=\nListenStream=127.0.0.1:9091\n', mode=0o644)
        command('systemctl', 'unmask', 'cockpit.socket')
        command('systemctl', 'daemon-reload')
        command('systemctl', 'start', 'cockpit.socket')
    else:
        command('systemctl', 'stop', 'cockpit.socket', 'cockpit.service')
        command('systemctl', 'mask', 'cockpit.socket')
    atomic(CONFIG / 'cockpit.json', json.dumps({'enabled': enabled, 'origin': origin}) + '\n')
    return {'enabled': enabled, 'separate_system_login': True, 'privileged': True}


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['boot']:
        boot()
    elif sys.argv[1:] == ['sample']:
        sample()
        # In this process, to save a second start of Python. A failed sample skips it.
        wc_orb.reconcile()
    elif sys.argv[1:] == ['save-captures']:
        import wc_capture
        wc_capture.save_leftovers()
    elif sys.argv[1:] == ['shutdown']:
        breadcrumb(snapshot(), 'shutdown')

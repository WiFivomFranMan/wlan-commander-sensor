"""Managed diagnostic jobs; reserve before invoking any radio-changing tool."""
import json
from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import wc_capabilities
import wc_resources
import httpx
import wc_results

REQUESTS = Path('/run/wc-tools/requests')
DATA = Path('/data/tools')


def job_unit(tool):
    if tool not in ('profiler', 'kismet', 'scanner', 'capture'):
        raise ValueError('unsupported managed tool')
    return 'wc-tool-' + tool + '.service'


def command(tool, interface, frequency=None, options=None):
    job_unit(tool)
    options = options or {}
    flags = ('debug', 'noprep', 'noAP', 'no11r', 'no11ax', 'no11be', 'noprofilertlv', 'oui_update', 'no_bpf_filters')
    if not isinstance(options, dict) or set(options) - set(flags) - {'ssid', 'wpa3_personal_transition'}:
        raise ValueError('unsupported Profiler options')
    if any(key in options and type(options[key]) is not bool for key in (*flags, 'wpa3_personal_transition')):
        raise ValueError('Profiler flags must be boolean')
    extra = ['--' + key for key in flags if options.get(key)]
    if options.get('wpa3_personal_transition'):
        extra += ['--security-mode', 'wpa3-mixed']
    if 'ssid' in options:
        ssid = options['ssid']
        if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or '\0' in ssid:
            raise ValueError('SSID must contain 1–32 bytes and no NUL')
        extra += ['-s', ssid]
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface) or interface.startswith('-'):
        raise ValueError('invalid radio interface')
    if tool == 'profiler':
        if not isinstance(frequency, int) or not 2000 <= frequency <= 7200:
            raise ValueError('Profiler requires an explicit frequency in MHz')
        return ['/opt/wlanpi-profiler/bin/profiler', '-i', interface, '-f', str(frequency),
                '--files_path', str(DATA / 'profiler/reports'), *extra]
    if options:
        raise ValueError('This tool does not accept Profiler options')
    if tool == 'capture':
        return ['/usr/bin/tcpdump', '-U', '-s', '0', '-i', interface, '-C', '64', '-W', '4',
                '-w', str(DATA / 'capture/captures' / ('capture-' + str(time.time_ns()) + '.pcap'))]
    if tool == 'scanner':
        if frequency is not None:
            raise ValueError('Scanner chooses available scan frequencies')
        return ['/usr/bin/scandump', interface, str(DATA / 'scanner/captures' / ('scan-' + str(time.time_ns()) + '.pcap'))]
    if frequency is not None:
        raise ValueError('Kismet manages its own channel hopping')
    return ['/usr/bin/kismet', '--no-ncurses', '-c', interface,
            '--log-prefix', str(DATA / 'kismet/captures')]


def start(tool, interface, frequency=None, options=None, *, runtime_seconds=None, run_id=None, owner=None):
    command(tool, interface, frequency, options)
    with ownership_lock(tool):
        return _start(tool, interface, frequency, options, runtime_seconds=runtime_seconds, run_id=run_id, owner=owner)


@contextmanager
def ownership_lock(tool):
    job_unit(tool)
    REQUESTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (REQUESTS / (tool + '.lock')).open('a') as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def stop_automation(tool, run_id):
    # Start and stop are serialized so an old run cannot stop its replacement.
    with ownership_lock(tool):
        marker = REQUESTS / (tool + '.automation')
        if marker.is_file() and marker.read_text().strip() == run_id:
            stop(tool)
            if marker.is_file() and marker.read_text().strip() == run_id:
                marker.unlink()


def _start(tool, interface, frequency=None, options=None, *, runtime_seconds=None, run_id=None, owner=None):
    command(tool, interface, frequency, options)
    if runtime_seconds is not None and (type(runtime_seconds) is not int or not 1 <= runtime_seconds <= 900):
        raise ValueError('Invalid job time limit')
    if run_id is not None and (tool not in ('scanner', 'capture') or not re.fullmatch(r'[0-9a-f]{32}', run_id)):
        raise ValueError('Invalid automation run')
    if run_id:
        import shutil
        if shutil.disk_usage(DATA.parent).free < 300 * 1024 * 1024:
            raise ValueError('At least 300 MiB free storage is required for an automated radio test')
    if tool == 'capture':
        import shutil
        # Up to 256 MB, and as much again: it is copied to Results before the first copy is deleted. With less
        # room the copy failed at the end and the whole capture was lost.
        if shutil.disk_usage(DATA.parent).free < 600 * 1024 * 1024:
            raise ValueError('Storage is nearly full: a capture needs 600 MiB. Delete files you no longer need, then try again.')
    radios = wc_capabilities.radio_inventory()
    radio = next((r for r in radios if interface in r['interfaces'] and r['verified']), None)
    listen_only = tool == 'profiler' and bool((options or {}).get('noAP'))
    required = ['monitor'] if listen_only else wc_capabilities.TOOLS[tool]['modes']
    if radio is None or not set(required).issubset(radio['modes']):
        raise ValueError('This radio cannot be used for this tool. Choose another one.')
    if tool == 'capture' or (tool == 'scanner' and run_id):
        from wc_capture import preflight
        preflight(interface)
        if tool == 'capture' and frequency is not None and not any(c['mhz'] == frequency and not c['disabled'] for c in radio['frequencies']):
            raise ValueError('This radio cannot capture on that channel.')
    if tool == 'profiler':
        channel = next((c for c in radio['frequencies'] if c['mhz'] == frequency), None)
        if not channel or channel['disabled'] or (not listen_only and (channel['no_ir'] or channel['radar'])):
            raise ValueError('This radio may not open a network on that channel. Choose another one.')
    lease = wc_resources.call(dict(op='acquire', resources=[radio['resource'], 'tool-' + tool],
                                   owner=owner or wc_capabilities.TOOLS[tool]['label'], job=tool))
    REQUESTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    request = REQUESTS / (tool + '.json')
    try:
        # /run/wc-tools is root-only; tokens never enter command lines or job status.
        with request.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(dict(token=lease['token'], resources=[radio['resource'], 'tool-' + tool],
                           interface=interface, frequency=frequency, options=options, run_id=run_id), stream)
        if run_id:
            from wc_identity import atomic
            atomic(REQUESTS / (tool + '.automation'), run_id)
        else:
            (REQUESTS / (tool + '.automation')).unlink(missing_ok=True)
        (REQUESTS / (tool + '.failed')).unlink(missing_ok=True)
        subprocess.run(['systemd-run', '--quiet', '--collect', '--service-type=exec',
                        '--unit=' + job_unit(tool), '--property=KillMode=mixed',
                        '--property=TimeoutStopSec=15s', *(['--property=LimitFSIZE=268435456'] if run_id else []),
                        *(['--property=RuntimeMaxSec=' + str(runtime_seconds or 900) + 's'] if runtime_seconds or tool in ('capture', 'scanner') else []), '/usr/local/sbin/wc-tools', 'worker',
                        '--tool', tool], check=True, timeout=15, capture_output=True, text=True)
        # ExecStart launching is not sufficient: wait for the worker's acknowledgement.
        ready, failed = REQUESTS / (tool + '.ready'), REQUESTS / (tool + '.failed')
        for _ in range(500 if tool == 'kismet' else 50):
            if ready.exists() and ready.read_text() == lease['token']:
                return dict(job=tool, state='running', interface=interface)
            if subprocess.run(['systemctl', 'is-active', '--quiet', job_unit(tool)]).returncode:
                raise ValueError(failed.read_text() if failed.is_file() else
                                 'The tool stopped while it was starting. Try again, or choose another radio.')
            time.sleep(.1)
        raise ValueError('The tool did not start in time. Wait a moment and try again.')
    except BaseException:
        subprocess.run(['systemctl', 'stop', job_unit(tool)], capture_output=True, timeout=20)
        wc_resources.call(dict(op='release', token=lease['token']))
        if run_id:
            (REQUESTS / (tool + '.automation')).unlink(missing_ok=True)
        raise
    finally:
        request.unlink(missing_ok=True)


def stop(tool):
    done = subprocess.run(['systemctl', 'stop', job_unit(tool)], timeout=25)
    if done.returncode not in (0, 5):    # 5: there is no such unit, so the tool is not running
        done.check_returncode()
    return dict(job=tool, state='stopped')


def worker(tool):
    job_unit(tool)
    request = REQUESTS / (tool + '.json')
    spec = json.loads(request.read_text())
    request.unlink()
    argv = command(tool, spec['interface'], spec['frequency'], spec.get('options'))
    wc_resources.call(dict(op='validate', token=spec['token'], resources=spec['resources']))
    wc_resources.call(dict(op='attach', token=spec['token']))
    home = DATA / tool
    (home / 'reports').mkdir(mode=0o700, parents=True, exist_ok=True)
    (home / 'captures').mkdir(mode=0o700, exist_ok=True)
    env = dict(os.environ, HOME=str(home))
    child = None
    run_id = spec.get('run_id') or wc_results.create(tool, {'interface': spec['interface'], 'frequency': spec['frequency']}, 'running')['id']
    run_directory = home / 'runs' / run_id
    if tool in ('capture', 'scanner'):
        run_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if tool == 'capture':
            argv[argv.index('-w') + 1] = str(run_directory / 'capture.pcap')
        else:
            argv[2] = str(run_directory / 'scan.pcap')
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    ready = REQUESTS / (tool + '.ready')
    interfaces = ExitStack()
    try:
        if stopping:
            return 0
        if tool == 'scanner':
            if spec.get('run_id'):
                from wc_capture import preflight
                preflight(spec['interface'])
            from wc_scan import managed_interface
            argv[1] = interfaces.enter_context(managed_interface(spec['interface']))
        if tool == 'capture':
            from wc_capture import monitor, capture_output
            argv[argv.index('-i') + 1] = interfaces.enter_context(monitor(spec['interface'], spec['frequency']))
            scratch, account = interfaces.enter_context(capture_output(run_directory))
            argv[argv.index('-w') + 1] = str(scratch / 'capture.pcap')
            argv += ['-Z', account]
        if tool == 'kismet':
            import wc_gateway
            argv += wc_gateway.prepare_kismet(home)
        child = subprocess.Popen(argv, env=env, start_new_session=True)
        if stopping:
            terminate(signal.SIGTERM, None)
        # Detect immediate CLI/configuration failures, not just a successful fork.
        time.sleep(.5)
        if child.poll() is not None:
            return child.returncode or 1
        if tool == 'kismet':
            import wc_gateway
            for attempt in range(20):
                try:
                    wc_gateway.ready_kismet()
                    break
                except (OSError, ValueError, httpx.HTTPError):
                    if attempt == 19 or stopping or child.poll() is not None:
                        raise
                    time.sleep(.1)
        with ready.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(spec['token'])
        return child.wait()
    except ValueError as error:    # _start, in the console's process, passes this on to the owner
        if not ready.exists():
            (REQUESTS / (tool + '.failed')).write_text(str(error)[:300])
        raise
    finally:
        ready.unlink(missing_ok=True)
        try:
            if child is not None and child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        finally:
            cleanup_failed = True
            try:
                interfaces.close()
                cleanup_failed = False
            finally:
                wc_results.finish(run_id, 'failed' if cleanup_failed or child is None or child.returncode not in (0, -signal.SIGTERM) else 'completed')
                if tool in ('capture', 'scanner'):
                    wc_results.link_directory(run_id, run_directory, tool)
                marker = REQUESTS / (tool + '.automation')
                if spec.get('run_id') and marker.exists() and marker.read_text().strip() == run_id:
                    marker.unlink(missing_ok=True)

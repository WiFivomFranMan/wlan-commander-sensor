"""Private bounded worker interface and strict custom-test store."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

import wc_radius
from wc_identity import atomic

WORKER = Path('/usr/local/libexec/wc-radius-worker')
MAX_CAPTURE = 50 * 1024 * 1024
MAX_RESULT = 32 * 1024 * 1024


def tests_dir():
    return wc_radius.DATA / 'tests'


def available():
    import wc_radius_native
    return WORKER.is_file() and wc_radius_native.available()


def _legacy_worker(request, cancelled=lambda: False, timeout=120):
    if not WORKER.is_file():
        raise ValueError('RADIUS analysis worker is not installed in this image')
    command = [str(WORKER)]
    if Path('/usr/bin/prlimit').is_file():
        command = ['/usr/bin/prlimit', '--as=536870912', '--cpu=120', '--fsize=67108864', '--', *command]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=error, start_new_session=True)
        try:
            process.stdin.write(json.dumps(request).encode()); process.stdin.close()
            deadline = time.monotonic() + timeout
            while process.poll() is None:
                if cancelled():
                    raise InterruptedError('RADIUS analysis cancelled')
                if time.monotonic() >= deadline or os.fstat(output.fileno()).st_size > MAX_RESULT:
                    raise ValueError('RADIUS analysis exceeded its time/output limit')
                time.sleep(.05)
            if process.returncode:
                # Never echo dissector errors, filenames, custom scripts or packet data.
                raise ValueError('RADIUS worker failed; check the capture and custom tests')
            output.seek(0)
            data = output.read(MAX_RESULT + 1)
            if len(data) > MAX_RESULT:
                raise ValueError('RADIUS report exceeds its output limit')
            return json.loads(data)
        finally:
            # Also terminate orphaned tshark descendants after the worker exits.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)


def worker(request, cancelled=lambda: False, timeout=120, private=None):
    result = _legacy_worker(request, cancelled, timeout)
    if request.get('op') != 'analyze':
        return result
    import wc_radius_native
    # Native RC6 is authoritative for passive protocol diagnostics. The older
    # Rust suite is separately retained for controlled-transfer/custom checks.
    result['native'] = wc_radius_native.analyze(request['capture'], request.get('ports', []), private, cancelled, timeout)
    result['native_findings'] = wc_radius_native.findings(result['native'])
    result['supplemental_suite'] = result['suite']
    result['suite'] = 'commander-radius-2'
    result['diagnostic_verdict'] = result['native']['verdict']
    result['supplemental_sessions_found'] = result['sessions_found']
    result['sessions_found'] = result['native']['summary']['sessions']
    result['native_sessions_found'] = result['sessions_found']
    result['evidence'] = ('Native RC6 supplies capture-aware protocol diagnostics. Supplemental Rust checks describe '
                          'controlled lab expectations and are not a second compliance verdict. Unreadable or partial evidence remains inconclusive.')
    # A passive capture cannot prove that an absent Stop is a missing NAS record.
    # A controlled run with measured lifecycle may still evaluate that condition.
    if not request.get('transfer'):
        lifecycle = next((r for r in result['native']['rules'] if r['id']=='WBA-S1'), None)
        if lifecycle and lifecycle['result']=='NOT_EVALUATED':
            for report in result.get('reports', []):
                for finding in report['results']:
                    if finding['test_id'] in ('acct.sequence.start_update_stop_present','acct.sequence.stop_record_last'):
                        finding['outcome'] = {'skip':{'reason':'Capture does not establish that this session ended; see native WBA-S1'}}
                summary = report['summary']
                for key, tag in [('passed','pass'),('failed','fail'),('skipped','skip'),('errors','error')]:
                    summary[key] = sum((v['outcome'] if isinstance(v['outcome'],str) else next(iter(v['outcome'])))==tag for v in report['results'])
    return result


def catalog():
    import wc_radius_native
    result = _legacy_worker({'op': 'catalog', 'test_dir': str(tests_dir())}, timeout=20)
    result.update(native_rules=wc_radius_native.catalog(), native_version=wc_radius_native.VERSION,
                  native_available=wc_radius_native.available(), supplemental_suite=result['suite'], suite='commander-radius-2')
    return result


def validate(yaml):
    if not isinstance(yaml, str) or not 1 <= len(yaml.encode()) <= 65536:
        raise ValueError('Custom tests must contain 1–65536 bytes of YAML')
    return worker({'op': 'validate', 'yaml': yaml}, timeout=20)


def custom_listing():
    if not tests_dir().exists():
        return []
    result = []
    for path in sorted(tests_dir().glob('*.yaml'))[:100]:
        if path.is_symlink() or path.stat().st_size > 65536:
            raise ValueError('Invalid custom-test file')
        result.append({'id': path.stem, 'yaml': path.read_text()})
    return result


def custom_update(identifier, yaml=None):
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}', identifier) or identifier.startswith('.'):
        raise ValueError('Invalid custom-test ID')
    # Share the engine lock so a running test uses an immutable test snapshot.
    import wc_radius_pki as pki
    with pki.locked():
        tests_dir().mkdir(mode=0o700, exist_ok=True)
        path = tests_dir() / (identifier + '.yaml')
        if yaml is None:
            path.unlink(missing_ok=True)
        else:
            metadata = validate(yaml)
            if metadata['id'] != identifier:
                raise ValueError('The YAML ID must match the custom-test ID')
            if not path.exists() and len(list(tests_dir().glob('*.yaml'))) >= 100:
                raise ValueError('At most 100 custom tests are supported')
            # Check against the built-in catalog and all other custom definitions.
            before = path.read_text() if path.exists() else None
            atomic(path, yaml)
            try:
                catalog()
            except BaseException:
                if before is None:
                    path.unlink()
                else:
                    atomic(path, before)
                raise
    return custom_listing()

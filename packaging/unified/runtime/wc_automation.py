"""Durable, serialized automation jobs; shared radio workers retain ownership."""
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import time
import threading

import wc_integrations as auth
import wc_results
import wc_jobs
import wc_diagnostics

TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}
STOP = threading.Event()


def _public(row):
    value = dict(row)
    value['spec'] = json.loads(value['spec'])
    value['result'] = json.loads(value['result']) if value['result'] else None
    if value['spec']['kind'].startswith('radius-'):
        import wc_radius_progress
        value['progress'] = wc_radius_progress.read(value['id'])
    return value


def submit(principal, request_id, spec):
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise ValueError('Supply a request ID of 1–128 characters')
    maximum = 86400 if spec.get('kind') == 'radius-live' else 900
    if type(spec.get('seconds')) is not int or not 1 <= spec['seconds'] <= maximum:
        raise ValueError('Test duration is outside the supported bounds')
    owner = principal.get('id', 'owner')
    serialized = json.dumps(spec, sort_keys=True, allow_nan=False)
    # A completed request may have consumed its private inputs or upload. A
    # retry returns that caller's existing job before checking new-run inputs.
    with auth.database() as db:
        previous=db.execute('SELECT * FROM jobs WHERE principal=? AND request_id=?',(owner,request_id)).fetchone()
        if previous:
            if previous['spec']!=serialized:
                raise ValueError('This request ID was already used for different settings')
            return _public(previous)
    auth.validate_job(principal, spec)
    # BEGIN IMMEDIATE prevents concurrent duplicate requests or queue overflow.
    with auth.database() as db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT * FROM jobs WHERE principal=? AND request_id=?', (owner, request_id)).fetchone()
        if previous:
            if previous['spec'] != serialized:
                raise ValueError('This request ID was already used for different settings')
            return _public(previous)
        if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running','cancel_requested')").fetchone()[0] >= 32:
            raise ValueError('Automation queue is full')
        identifier = secrets.token_hex(16)
        now = time.time()
        db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)',
                   (identifier, owner, request_id, now, now, 'queued', serialized, None))
        auth._audit(db, owner, 'job.submit', identifier)
        row = db.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
    value = _public(row)
    import wc_mqtt
    wc_mqtt.notify({'job_id': identifier, 'state': 'queued'})
    return value


def get(identifier, principal):
    with auth.database() as db:
        row = db.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
    if row is None or (principal['kind'] == 'integration' and row['principal'] != principal['id']):
        raise PermissionError('Job is unavailable to this caller')
    return _public(row)


def listing(principal):
    with auth.database() as db:
        if principal['kind'] == 'integration':
            rows = db.execute('SELECT * FROM jobs WHERE principal=? ORDER BY created DESC LIMIT 100', (principal['id'],)).fetchall()
        else:
            rows = db.execute('SELECT * FROM jobs ORDER BY created DESC LIMIT 100').fetchall()
    return [_public(row) for row in rows]


def cancel(identifier, principal):
    value = get(identifier, principal)
    if value['state'] not in TERMINAL:
        with auth.database() as db:
            db.execute("UPDATE jobs SET state='cancel_requested',updated=? WHERE id=? AND state IN ('queued','running')",
                       (time.time(), identifier))
            auth._audit(db, principal.get('id', 'owner'), 'job.cancel', identifier)
    return get(identifier, principal)


def update(identifier, state, result=None):
    with auth.database() as db:
        cursor = db.execute('UPDATE jobs SET state=?,updated=?,result=? WHERE id=?' +
                            (" AND state='queued'" if state == 'running' else ''),
                            (state, time.time(), json.dumps(result, allow_nan=False) if result is not None else None, identifier))
        if not cursor.rowcount:
            return False
        auth._audit(db, 'worker', 'job.' + state, identifier)
    # Only fixed, non-sensitive transition fields leave the device.
    import wc_mqtt
    wc_mqtt.notify({'job_id': identifier, 'state': state})
    return True


def cancelled(job):
    with auth.database() as db:
        row = db.execute('SELECT state FROM jobs WHERE id=?', (job['id'],)).fetchone()
    return (STOP.is_set() or row is None or row['state'] == 'cancel_requested'
            or (job['principal'] != 'owner' and auth.principal(job['principal']) is None))


def reconcile():
    """A restart never replays a test whose start might already have happened."""
    with auth.database() as db:
        rows = db.execute("SELECT * FROM jobs WHERE state IN ('running','cancel_requested')").fetchall()
    for row in rows:
        job = _public(row)
        if job['spec']['kind'] in ('scanner', 'capture'):
            # A single daemon owns automated workers; stop only matching runs.
            stop_radio(job)
        state = 'cancelled' if job['state'] == 'cancel_requested' else 'interrupted'
        update(job['id'], state)
        wc_results.finish(job['id'], 'stopped' if state == 'cancelled' else 'failed')


def stop_radio(job):
    tool = job['spec']['kind']
    wc_jobs.stop_automation(tool, job['id'])


def execute(job):
    spec = job['spec']
    principal = auth.principal(job['principal']) if job['principal'] != 'owner' else {'kind': 'browser'}
    if principal is None or cancelled(job):
        update(job['id'], 'cancelled')
        return
    if job['spec']['kind'].startswith('radius-'):
        execute_radius(job, principal)
        return
    process = None
    radio_started = False
    state, result = 'failed', None
    try:
        target = auth.validate_job(principal, spec)
        if cancelled(job):
            state = 'cancelled'
            return
        kind = spec['kind']
        result_kind = kind if kind in ('capture', 'scanner') else 'diagnostic'
        wc_results.create(result_kind, {'automation_id': job['id'], 'caller': job['principal'],
                                        **spec}, 'running', identifier=job['id'])
        if not update(job['id'], 'running'):
            state = 'cancelled'
            return
        deadline = time.monotonic() + spec['seconds']
        if kind in ('scanner', 'capture'):
            wc_jobs.start(kind, spec['interface'], spec.get('frequency'),
                          runtime_seconds=spec['seconds'], run_id=job['id'],
                          owner='Integration ' + job['principal'])
            radio_started = True
            while time.monotonic() < deadline and not cancelled(job):
                status = subprocess.run(['systemctl', 'is-active', '--quiet', wc_jobs.job_unit(kind)],
                                        capture_output=True, timeout=5)
                if status.returncode:
                    break
                time.sleep(.5)
            if cancelled(job):
                state = 'cancelled'
            else:
                stop_radio(job)
                radio_started = False
                with wc_results.database() as db:
                    row = db.execute('SELECT state FROM runs WHERE id=?', (job['id'],)).fetchone()
                state = 'completed' if row and row['state'] == 'completed' else 'failed'
        else:
            # DNS uses the validated query name; ping/trace use the pinned IP.
            operand = spec['target'] if kind == 'dns' else target
            command = [*wc_diagnostics.COMMANDS[kind], operand]
            # Spooling avoids PIPE deadlock and prevents unbounded process output.
            import tempfile
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
                while process.poll() is None and time.monotonic() < deadline and not cancelled(job):
                    time.sleep(.2)
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=3)
                output.seek(0)
                result = {'exit_code': process.returncode, 'output': output.read(8192).decode(errors='replace')}
                state = 'cancelled' if cancelled(job) else 'completed' if process.returncode == 0 else 'failed'
    except (ValueError, PermissionError, OSError, subprocess.SubprocessError):
        # Do not persist exception text: it can include credentials/paths.
        result = {'error': 'Test failed; inspect the local device journal'}
    finally:
        if radio_started:
            try:
                stop_radio(job)
                with wc_results.database() as db:
                    restored = db.execute('SELECT state FROM runs WHERE id=?', (job['id'],)).fetchone()
                if not restored or restored['state'] != 'completed':
                    state, result = 'failed', {'error': 'Radio worker failed; restoration is unconfirmed'}
            except (OSError, ValueError, subprocess.SubprocessError):
                state, result = 'failed', {'error': 'Radio restoration is unconfirmed'}
        wc_results.finish(job['id'], 'failed' if state in ('failed', 'interrupted') else 'stopped' if state == 'cancelled' else 'completed', result=result)
        update(job['id'], state, result)


def execute_radius(job, principal):
    spec = job['spec']
    import wc_radius_jobs
    state, result = 'failed', {'error':'RADIUS test failed; check engine readiness, capture and device logs'}
    try:
        if not update(job['id'], 'running'):
            state, result = 'cancelled', {'reason':'Test cancelled before starting'}
            return
        result = wc_radius_jobs.execute(job, principal, lambda: cancelled(job))
        state = 'cancelled' if cancelled(job) else 'completed'
    except InterruptedError:
        state, result = 'cancelled', {'reason':'Test cancelled'}
    except (ValueError, PermissionError) as error:
        result = {'error':str(error)[:512]}
        if cancelled(job):
            state, result = 'cancelled', {'reason':'Test cancelled'}
    except (OSError, subprocess.SubprocessError):
        if cancelled(job):
            state, result = 'cancelled', {'reason':'Test cancelled'}
    finally:
        wc_results.finish(job['id'], 'stopped' if state == 'cancelled' else state, result=result)
        update(job['id'], state, result)
        import wc_radius_progress
        wc_radius_progress.write(job['id'], state.capitalize())
        if spec.get('input_id'):
            import wc_radius_inputs
            try:
                wc_radius_inputs.delete(spec['input_id'], principal)
            except (OSError, ValueError, PermissionError):
                pass


def run():
    import fcntl
    auth.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (auth.ROOT / 'worker.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGTERM, lambda *_: STOP.set())
        signal.signal(signal.SIGINT, lambda *_: STOP.set())
        import wc_radius_jobs
        wc_radius_jobs.recover()
        reconcile()
        queue = auth.queue_connection()
        try:
            while not STOP.is_set():
                wc_radius_jobs.recover()
                row = next_job(queue)
                if row:
                    execute(_public(row))
                else:
                    STOP.wait(POLL_SECONDS)
        finally:
            queue.close()


POLL_SECONDS = 1


def next_job(queue):
    # fetchall() ends the statement, so no read snapshot outlives the poll
    # and WAL checkpoints are never held back by the idle worker.
    rows = queue.execute("SELECT * FROM jobs WHERE state IN ('queued','cancel_requested') ORDER BY created LIMIT 1").fetchall()
    return rows[0] if rows else None


if __name__ == '__main__':
    run()

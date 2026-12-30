"""Shared run/artifact index. Never accept a filesystem path from a client."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import re
import sqlite3
import time

ROOT = Path('/data/reports/console')
TOOLS = Path('/data/tools')
KINDS = {'capture', 'profiler', 'kismet', 'scanner', 'diagnostic', 'lan-speed', 'radius', 'spectrum', 'rf-test'}


SCHEMA = ('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, kind TEXT, created REAL, state TEXT, metadata TEXT)',
          'CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, run_id TEXT, name TEXT, path TEXT UNIQUE, kind TEXT, created REAL)')
# Runtime-only state: the index signature lives in RAM, so an unchanged tree
# costs no storage writes and a reboot simply re-indexes once.
RUNTIME = Path('/run/wc-console')
FULL_INDEX_SECONDS = 3600  # the directory signature catches every add, rename and delete
_ready = set()


@contextmanager
def database():
    path = ROOT / 'index.sqlite'
    if not path.exists():
        _ready.discard(path)
        # Once per process: a same-mode chmod still rewrites the inode.
        ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if path not in _ready:
            if path.stat().st_mode & 0o777 != 0o600:
                path.chmod(0o600)
            db.execute('PRAGMA journal_mode=WAL')
            for statement in SCHEMA:
                db.execute(statement)
            db.commit()
            _ready.add(path)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def retire_health():
    """Remove the former 24 h on-disk health table; history is in RAM now."""
    path = ROOT / 'index.sqlite'
    if not path.exists():
        return False
    with database() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='health'").fetchone():
            return False
        db.execute('DROP TABLE health')
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute('VACUUM')
    finally:
        db.close()
    return True


def create(kind, metadata, state='completed', identifier=None):
    if kind not in KINDS or not isinstance(metadata, dict) or state not in ('running', 'completed', 'failed', 'stopped'):
        raise ValueError('Invalid result')
    text = json.dumps(metadata, allow_nan=False)
    if len(text.encode()) > 65536:
        raise ValueError('Result metadata is too large')
    identifier = identifier or secrets.token_hex(16)
    if not re.fullmatch(r'[0-9a-f]{32}', identifier):
        raise ValueError('Invalid run ID')
    with database() as db:
        db.execute('INSERT INTO runs VALUES (?, ?, ?, ?, ?)', (identifier, kind, time.time(), state, text))
    if 'automation_id' not in metadata:
        import wc_mqtt
        wc_mqtt.notify({'job_id': identifier, 'state': 'cancelled' if state == 'stopped' else state})
    return {'id': identifier, 'kind': kind, 'state': state, 'metadata': metadata}


def known(identifier):
    with database() as db:
        return db.execute('SELECT 1 FROM runs WHERE id=?', (identifier,)).fetchone() is not None


def made_at(identifier, seconds):
    """A run that was found later stands in the list where it belongs: when it was recorded."""
    with database() as db:
        db.execute('UPDATE runs SET created=? WHERE id=?', (seconds, identifier))


def finish(identifier, state, result=None):
    if state not in ('completed', 'failed', 'stopped'):
        raise ValueError('Invalid run state')
    with database() as db:
        row = db.execute('SELECT metadata FROM runs WHERE id=?', (identifier,)).fetchone()
        db.execute('UPDATE runs SET state=? WHERE id=?', (state, identifier))
        if result is not None:
            row = db.execute('SELECT metadata FROM runs WHERE id=?', (identifier,)).fetchone()
            if row:
                metadata = json.loads(row[0])
                metadata['result'] = result
                db.execute('UPDATE runs SET metadata=? WHERE id=?', (json.dumps(metadata, allow_nan=False), identifier))
    if row and 'automation_id' not in json.loads(row[0]):
        import wc_mqtt
        wc_mqtt.notify({'job_id': identifier, 'state': 'cancelled' if state == 'stopped' else state})


def _tree_signature():
    """Directory names and mtimes under TOOLS; a new or removed file changes one."""
    import hashlib
    digest = hashlib.sha256()
    for directory, dirs, _files in os.walk(TOOLS, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
        digest.update(f'{Path(directory).relative_to(TOOLS)}\0{os.stat(directory).st_mtime_ns}\0'.encode())
    return digest.hexdigest()


def index_files(force=False):
    """Index new artifact files when the tree changed, or every few minutes.

    Called from the 15 s sampler; an unchanged tree is checked by stat alone,
    without opening the database.
    """
    if not TOOLS.exists():
        return False
    signature = _tree_signature()
    state = RUNTIME / 'index-signature.json'
    try:
        last = json.loads(state.read_text())
    except (OSError, ValueError):
        last = {}
    now = time.monotonic()
    if not force and last.get('signature') == signature and now - last.get('at', -1e9) < FULL_INDEX_SECONDS:
        return False
    _index_files()
    from wc_identity import atomic
    atomic(state, json.dumps({'signature': signature, 'at': now}))
    return True


def _index_files():
    # Bounded metadata scan, no hashing/reading capture contents. Ignore symlinks.
    count = 0
    with database() as db:
        for directory, dirs, files in os.walk(TOOLS, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
            for name in sorted(files):
                count += 1
                if count > 10000:
                    return
                path = Path(directory) / name
                if path.is_symlink() or (path.suffix.lower() not in ('.pcap', '.pcapng', '.kismet', '.json', '.csv', '.pdf') and not re.search(r'\.pcap[0-9]+$', name)):
                    continue
                if not path.is_file() or not path.resolve().is_relative_to(TOOLS.resolve()):
                    continue
                kind = path.relative_to(TOOLS).parts[0]
                db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, NULL, ?, ?, ?, ?)',
                           (secrets.token_hex(16), name, str(path.relative_to(TOOLS)), kind, path.stat().st_mtime))


def download_name(name, created):
    """The name a file gets on the owner's computer. tcpdump numbers its files capture.pcap0, .pcap1, which no
    program there opens, and every run has the same names: the time tells them apart, a part number follows."""
    match = re.fullmatch(r'(capture|scan)\.pcap([0-9]*)|(.+)\.pcap([0-9]+)', name)
    if not match:
        return name
    stem, part = match[1] or match[3], int(match[2] or match[4] or 0)
    stamp = time.strftime('-%Y%m%d-%H%M%SZ', time.gmtime(created)) if match[1] else ''
    return stem + stamp + (f'-part{part + 1}' if part else '') + '.pcap'


def listing(limit=100, offset=0, kind=None):
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 1000000:
        raise ValueError('Invalid results page')
    if kind is not None and kind not in KINDS:
        raise ValueError('Invalid result kind')
    where = ' WHERE kind=?' if kind else ''
    args = (kind,) if kind else ()
    with database() as db:
        runs = [dict(row) for row in db.execute('SELECT * FROM runs' + where + ' ORDER BY created DESC,id DESC LIMIT ? OFFSET ?', (*args, limit, offset))]
        artifacts = [dict(row) for row in db.execute('SELECT id,run_id,name,kind,created,path FROM artifacts' + where + ' ORDER BY created DESC,id DESC LIMIT ? OFFSET ?', (*args, limit, offset))]
        total_runs = db.execute('SELECT COUNT(*) FROM runs' + where, args).fetchone()[0]
        total_artifacts = db.execute('SELECT COUNT(*) FROM artifacts' + where, args).fetchone()[0]
    for run in runs:
        run['metadata'] = json.loads(run['metadata'])
    for entry in artifacts:
        # No size: the file was removed another way, over SSH for example.
        try:
            found = (TOOLS / entry.pop('path')).stat(follow_symlinks=False)
            entry['size'], written = found.st_size, found.st_mtime
        except OSError:
            entry['size'], written = None, entry['created']
        entry['download_name'] = download_name(entry['name'], written)
    return {'runs': runs, 'artifacts': artifacts, 'limit': limit, 'offset': offset,
            'total_runs': total_runs, 'total_artifacts': total_artifacts}


def link_directory(run_id, directory, kind):
    directory = Path(directory)
    if not directory.resolve().is_relative_to(TOOLS.resolve()):
        raise ValueError('Run directory is outside the artifact store')
    with database() as db:
        if not db.execute('SELECT id FROM runs WHERE id=?', (run_id,)).fetchone():
            raise ValueError('Run not found')
        for path in list(directory.rglob('*'))[:10000]:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory.resolve()):
                continue
            relative = str(path.relative_to(TOOLS))
            db.execute('INSERT OR IGNORE INTO artifacts VALUES (?,?,?,?,?,?)',
                       (secrets.token_hex(16), run_id, path.name, relative, kind, path.stat().st_mtime))
            db.execute('UPDATE artifacts SET run_id=? WHERE path=?', (run_id, relative))


def reconcile():
    # Active systemd workers survive portal restarts; only reconcile at boot.
    with database() as db:
        db.execute("UPDATE runs SET state='failed' WHERE state='running'")


def bundle(run_ids, artifact_ids):
    """Build a private bounded ZIP by IDs; filenames cannot select paths."""
    import csv
    import hashlib
    import io
    import tempfile
    import zipfile
    if not run_ids and not artifact_ids:
        raise ValueError('Select at least one run or artifact')
    if len(run_ids) > 100 or len(artifact_ids) > 100 or any(not re.fullmatch(r'[0-9a-f]{32}', item) for item in [*run_ids, *artifact_ids]):
        raise ValueError('Invalid investigation selection')
    with database() as db:
        runs = []
        for identifier in dict.fromkeys(run_ids):
            row = db.execute('SELECT * FROM runs WHERE id=?', (identifier,)).fetchone()
            if row is None:
                raise ValueError('Run not found')
            value = dict(row)
            value['metadata'] = json.loads(value['metadata'])
            runs.append(value)
            artifact_ids = [*artifact_ids, *[row[0] for row in db.execute('SELECT id FROM artifacts WHERE run_id=?', (identifier,))]]
    artifact_ids = list(dict.fromkeys(artifact_ids))
    if len(artifact_ids) > 100:
        raise ValueError('Select fewer artifacts per investigation')
    files = [(identifier, *artifact(identifier)) for identifier in artifact_ids]
    if sum(path.stat().st_size for _, path, _ in files) > 512 * 1024 * 1024:
        raise ValueError('Investigation exceeds the 512 MiB export limit')
    export = ROOT / 'exports'
    export.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix='investigation-', suffix='.zip', dir=export)
    os.close(fd)
    try:
        checksums, total = [], 0
        with zipfile.ZipFile(filename, 'w', compression=zipfile.ZIP_STORED) as archive:
            for identifier, path, name in files:
                digest = hashlib.sha256()
                destination = 'artifacts/' + identifier + '/' + download_name(name, path.stat().st_mtime)
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(descriptor, 'rb') as source, archive.open(destination, 'w') as target:
                    while chunk := source.read(1024 * 1024):
                        total += len(chunk)
                        if total > 512 * 1024 * 1024:
                            raise ValueError('Investigation exceeds the export limit')
                        digest.update(chunk)
                        target.write(chunk)
                checksums.append(digest.hexdigest() + '  ' + destination)
            archive.writestr('metadata.json', json.dumps({'runs': runs, 'artifact_ids': artifact_ids}, indent=2, allow_nan=False))
            table = io.StringIO()
            writer = csv.writer(table)
            writer.writerow(['id', 'kind', 'created', 'state'])
            writer.writerows([run[key] for key in ('id', 'kind', 'created', 'state')] for run in runs)
            archive.writestr('summary.csv', table.getvalue())
            archive.writestr('SHA256SUMS', '\n'.join(checksums) + '\n')
        return Path(filename)
    except BaseException:
        Path(filename).unlink(missing_ok=True)
        raise


def artifact(identifier):
    with database() as db:
        row = db.execute('SELECT name,path FROM artifacts WHERE id=?', (identifier,)).fetchone()
    if row is None:
        raise ValueError('Artifact not found')
    path = TOOLS / row['path']
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(TOOLS.resolve()):
        raise ValueError('Artifact is unavailable')
    return path, row['name']


def remove(identifier):
    """Delete one file the owner chose; its run stays in the history. The only way to free storage in the console."""
    import wc_integrations
    import wc_resources
    with wc_integrations.database() as jobs:
        waiting = [json.loads(row[0]).get('artifact_id') for row in
                   jobs.execute("SELECT spec FROM jobs WHERE state IN ('queued','running','cancel_requested')")]
    if identifier in waiting:
        raise ValueError('A test still uses this file. Wait for it to finish.')
    with database() as db:
        row = db.execute('SELECT a.path, a.kind, a.run_id, r.state FROM artifacts a LEFT JOIN runs r ON r.id = a.run_id WHERE a.id=?',
                         (identifier,)).fetchone()
        if row is None:
            raise ValueError('This file is already deleted.')
        writing = row['state'] == 'running' or (row['run_id'] is None and any(
            'tool-' + row['kind'] in lease['resources'] for lease in wc_resources.call({'op': 'status'})))
        if writing:
            raise ValueError('This file is still being written. Stop the tool first.')
        path = TOOLS / row['path']
        if path.is_symlink() or not path.resolve().is_relative_to(TOOLS.resolve()):
            raise ValueError('This file cannot be deleted here.')
        path.unlink(missing_ok=True)
        db.execute('DELETE FROM artifacts WHERE id=?', (identifier,))
    return {'deleted': identifier}

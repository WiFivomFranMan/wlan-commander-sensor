"""Internal storage-operation journal; writes metadata, never device payloads.

A qualified recovery adapter must supply a private persistent anchor outside all
regions being moved. Proof references are produced by trusted workers, not accepted
from an HTTP client. Journal phases do not qualify an adapter or authorize erasure.
"""
from contextlib import contextmanager
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

MAX_RECORD_BYTES = 65536
MAX_EVENTS = 128
DIGEST = re.compile(r'^[0-9a-f]{64}$')
ID = re.compile(r'^[0-9a-f]{32}$')
BINDING_FIELDS = ('device_identity_sha256', 'source_image_sha256',
                  'target_layout_sha256', 'recovery_adapter_sha256', 'journal_anchor_sha256')
COMMON = ('recovery_ready', 'layout_intent', 'layout_verified', 'payload_intent', 'payload_verified')
TAIL = ('boot_intent', 'boot_verified', 'committed')
TERMINAL = ('committed', 'cancelled', 'needs_recovery')


class JournalError(ValueError):
    pass


def _encoded(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError) as error:
        raise JournalError('Journal contains non-JSON evidence') from error


def _digest(value):
    return hashlib.sha256(_encoded(value)).hexdigest()


def _binding(value):
    if type(value) is not dict or set(value) != {'mode', *BINDING_FIELDS}:
        raise JournalError('Incomplete immutable transaction binding')
    if value['mode'] not in ('fresh', 'migration'):
        raise JournalError('Unknown transaction mode')
    if any(not isinstance(value[k], str) or not DIGEST.fullmatch(value[k]) for k in BINDING_FIELDS):
        raise JournalError('Bindings require complete SHA-256 digests')


def _phases(binding):
    if binding['mode'] == 'migration':
        return ('inspected', 'backup_verified') + COMMON + ('restore_intent', 'data_verified') + TAIL
    return ('inspected', 'fresh_verified') + COMMON + TAIL


def _can_cancel(records):
    return not any(r['phase'] == 'layout_intent' or r['phase'] in TERMINAL for r in records)


def _proof(phase, evidence, binding):
    # Digest references alone are not verification. Only the recovery worker,
    # after performing its real checks, may pass them to this internal layer.
    fields = {
        'inspected': ('observation_sha256',),
        'backup_verified': ('backup_manifest_sha256', 'verification_receipt_sha256'),
        'fresh_verified': ('factory_admission_sha256', 'verification_receipt_sha256'),
        'recovery_ready': ('recovery_adapter_sha256', 'journal_anchor_sha256',
                           'authenticated_network_receipt_sha256', 'offline_target_receipt_sha256'),
        'layout_intent': ('target_layout_sha256',),
        'layout_verified': ('target_layout_sha256', 'verification_receipt_sha256'),
        'payload_intent': ('source_image_sha256',),
        'payload_verified': ('source_image_sha256', 'verification_receipt_sha256'),
        'restore_intent': ('backup_manifest_sha256',),
        'data_verified': ('backup_manifest_sha256', 'verification_receipt_sha256'),
        'boot_intent': ('recovery_adapter_sha256',),
        'boot_verified': ('verification_receipt_sha256',),
        'committed': ('verification_receipt_sha256',),
        'cancelled': (),
        'needs_recovery': ('diagnostic_receipt_sha256',),
    }
    if phase not in fields or type(evidence) is not dict:
        raise JournalError('Unexpected or incomplete phase evidence')
    expected = set(fields[phase])
    if phase == 'layout_intent' and 'logical_metadata_sha256' in evidence:
        expected.add('logical_metadata_sha256')
    if set(evidence) != expected:
        raise JournalError('Unexpected or incomplete phase evidence')
    for key, value in evidence.items():
        if not isinstance(value, str) or not DIGEST.fullmatch(value):
            raise JournalError('Evidence requires complete SHA-256 digests')
        if key in binding and value != binding[key]:
            raise JournalError('Phase evidence differs from immutable binding')


def _validate_transition(records, phase, evidence):
    binding = records[0]['binding']
    current = records[-1]['phase']
    if current in TERMINAL:
        raise JournalError('Transaction is terminal')
    if phase == 'cancelled':
        if not _can_cancel(records):
            raise JournalError('Layout changes may have begun; resume or qualified restore is required')
    elif phase != 'needs_recovery':
        phases = _phases(binding)
        if phase != phases[phases.index(current) + 1]:
            raise JournalError('Cannot skip or reorder storage phases')
    _proof(phase, evidence, binding)
    if phase in ('restore_intent', 'data_verified'):
        backup = next(r['evidence']['backup_manifest_sha256'] for r in records if r['phase'] == 'backup_verified')
        if evidence['backup_manifest_sha256'] != backup:
            raise JournalError('Restore must use the verified backup')


def _check_file(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
        raise JournalError('Journal files must be private, owned regular files')


@contextmanager
def _directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise JournalError('Journal anchor must be absolute')
    # Walk without following symlinks, including parent components.
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise JournalError('Journal directory must be private and owned')
        yield fd
    finally:
        os.close(fd)


def _validate_records(values):
    """Validate history shared by file and reserved-raw journal anchors."""
    if type(values) is not list or not 0 < len(values) <= MAX_EVENTS:
        raise JournalError('Journal is empty or oversized')
    records = []
    for sequence, value in enumerate(values):
        try:
            record = copy.deepcopy(value)
            checksum = record.pop('record_sha256')
        except (KeyError, TypeError, AttributeError) as error:
            raise JournalError('Journal record is unreadable') from error
        if checksum != _digest(record) or type(record.get('sequence')) is not int or record['sequence'] != sequence:
            raise JournalError('Journal checksum or sequence mismatch')
        if set(record) != {'schema', 'transaction_id', 'sequence', 'previous_sha256', 'binding', 'phase', 'request_id', 'evidence'}:
            raise JournalError('Unexpected journal schema')
        if type(record['schema']) is not int or record['schema'] != 1 or not isinstance(record['transaction_id'], str) or not ID.fullmatch(record['transaction_id']):
            raise JournalError('Invalid transaction identity')
        if not isinstance(record['request_id'], str) or not ID.fullmatch(record['request_id']):
            raise JournalError('Invalid request identity')
        _binding(record['binding'])
        if sequence == 0:
            if record['phase'] != 'inspected' or record['previous_sha256'] is not None:
                raise JournalError('Invalid initial event')
            _proof(record['phase'], record['evidence'], record['binding'])
        else:
            previous = records[-1]
            if record['previous_sha256'] != previous['record_sha256'] or record['binding'] != previous['binding'] or record['transaction_id'] != previous['transaction_id']:
                raise JournalError('Journal binding or history changed')
            if record['request_id'] in {r['request_id'] for r in records}:
                raise JournalError('Duplicate committed request')
            _validate_transition(records, record['phase'], record['evidence'])
        record['record_sha256'] = checksum
        records.append(record)
    return records


def _load(fd):
    names = os.listdir(fd)
    events = sorted(n for n in names if re.fullmatch(r'[0-9]{8}\.json', n))
    if not events or len(events) > MAX_EVENTS or any(
            n not in events and n != '.lock' and not re.fullmatch(r'\.pending-[0-9a-f]{32}', n) for n in names):
        raise JournalError('Journal is empty, oversized or contains unexpected files')
    values = []
    for sequence, name in enumerate(events):
        if name != f'{sequence:08}.json':
            raise JournalError('Journal has a missing event')
        entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            _check_file(entry)
            raw = os.read(entry, MAX_RECORD_BYTES + 1)
        finally:
            os.close(entry)
        if len(raw) > MAX_RECORD_BYTES:
            raise JournalError('Journal record exceeds size limit')
        try:
            values.append(json.loads(raw))
        except (ValueError, TypeError) as error:
            raise JournalError('Journal record is unreadable') from error
    return _validate_records(values)


def _next_record(records, phase, evidence, *, expected_sequence, request_id, binding):
    """Build an unsealed event, or return None for an identical replay."""
    _binding(binding)
    if type(expected_sequence) is not int or expected_sequence < 0 or not isinstance(request_id, str) or not ID.fullmatch(request_id):
        raise JournalError('Invalid revision or request identity')
    current = records[-1]
    if binding != current['binding']:
        raise JournalError('Operation belongs to a different device, image, layout or recovery anchor')
    replay = next((r for r in records if r['request_id'] == request_id), None)
    if replay:
        if replay['phase'] != phase or replay['evidence'] != evidence:
            raise JournalError('Request identity reused with different contents')
        return None
    if current['sequence'] != expected_sequence:
        raise JournalError('Stale transaction revision')
    if len(records) >= MAX_EVENTS:
        raise JournalError('Journal event limit reached')
    _validate_transition(records, phase, evidence)
    return dict(schema=1, transaction_id=current['transaction_id'],
                sequence=current['sequence']+1, previous_sha256=current['record_sha256'],
                binding=copy.deepcopy(binding), phase=phase, request_id=request_id,
                evidence=copy.deepcopy(evidence))



def _append(fd, record):
    value = {**record, 'record_sha256': _digest(record)}
    encoded = _encoded(value)
    if len(encoded) > MAX_RECORD_BYTES:
        raise JournalError('Journal record exceeds size limit')
    pending = '.pending-' + uuid.uuid4().hex
    target = f"{record['sequence']:08}.json"
    entry = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(entry, 'wb') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.stat(target, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise JournalError('Refusing to replace an existing event')
        os.rename(pending, target, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(pending, dir_fd=fd)
        except FileNotFoundError:
            pass
    return value


def _resync(fd, record):
    """An interrupted/failed acknowledgement must be durable before replaying it."""
    entry = os.open(f"{record['sequence']:08}.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        _check_file(entry)
        os.fsync(entry)
    finally:
        os.close(entry)
    os.fsync(fd)


class Journal:
    """One operation in an adapter-selected, qualified persistent directory."""
    def __init__(self, directory):
        self.directory = Path(directory)

    @contextmanager
    def _locked(self):
        with _directory(self.directory) as fd:
            lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                _check_file(lock)
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield fd
            finally:
                os.close(lock)

    def create(self, binding, observation_sha256, request_id):
        _binding(binding)
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise JournalError('Invalid request identity')
        evidence = {'observation_sha256': observation_sha256}
        _proof('inspected', evidence, binding)
        with self._locked() as fd:
            if set(os.listdir(fd)) != {'.lock'}:
                raise JournalError('Transaction directory is not empty; inspect existing state')
            # Persist the adapter-created operation directory as well as its
            # eventual entries. The adapter still owns anchor qualification.
            parent = os.open('..', os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            record = dict(schema=1, transaction_id=uuid.uuid4().hex, sequence=0,
                          previous_sha256=None, binding=copy.deepcopy(binding), phase='inspected',
                          request_id=request_id, evidence=evidence)
            _append(fd, record)
            return self._snapshot(_load(fd))

    def read(self):
        with self._locked() as fd:
            return self._snapshot(_load(fd))

    @staticmethod
    def _snapshot(records):
        current = copy.deepcopy(records[-1])
        current.update(cancellation_allowed=_can_cancel(records),
                       verification_pending=current['phase'].endswith('_intent'),
                       terminal=current['phase'] in TERMINAL, mutation_authorized=False)
        return current

    def advance(self, phase, evidence, *, expected_sequence, request_id, binding):
        _binding(binding)
        if type(expected_sequence) is not int or expected_sequence < 0 or not isinstance(request_id, str) or not ID.fullmatch(request_id):
            raise JournalError('Invalid revision or request identity')
        with self._locked() as fd:
            records = _load(fd)
            record = _next_record(records, phase, evidence, expected_sequence=expected_sequence,
                                  request_id=request_id, binding=binding)
            if record is None:
                _resync(fd, records[-1])
                return self._snapshot(records)
            _append(fd, record)
            return self._snapshot(_load(fd))

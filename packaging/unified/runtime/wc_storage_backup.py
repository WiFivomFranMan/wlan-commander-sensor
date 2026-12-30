"""Bounded, read-only verification of off-device backup transfer chunks.

An internal worker supplies a manifest and independently measured source binding.
This verifies transfer integrity, not archive semantics, source consistency,
authenticity, restorability or permission to repartition. No device is opened.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

CHUNK_BYTES = 4 * 1024**2
READ_BYTES = 64 * 1024
MAX_BYTES = 1024**4
MAX_CHUNKS = MAX_BYTES // CHUNK_BYTES + 4
MAX_MANIFEST_BYTES = 32 * 1024**2
DIGEST = re.compile(r'^[0-9a-f]{64}$')
BINDINGS = {'device_identity_sha256', 'source_layout_sha256', 'snapshot_sha256'}
ROLES = {'raw_boot', 'root_a', 'root_b', 'data'}


class BackupError(ValueError):
    pass


def _encoded(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, TypeError) as error:
        raise BackupError('Backup metadata is not JSON') from error


def _digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def validate_manifest(manifest, expected_binding):
    """Validate coverage/limits, never treating caller hashes as qualification."""
    if type(expected_binding) is not dict or set(expected_binding) != BINDINGS or not all(
            _digest(value) for value in expected_binding.values()):
        raise BackupError('An independently measured complete source binding is required')
    if type(manifest) is not dict or set(manifest) != {'schema', 'binding', 'components'}:
        raise BackupError('Unexpected backup manifest fields')
    if type(manifest['schema']) is not int or manifest['schema'] != 1:
        raise BackupError('Unsupported backup schema')
    if manifest['binding'] != expected_binding:
        raise BackupError('Backup belongs to a different source snapshot/device/layout')
    components = manifest['components']
    if type(components) is not list or len(components) != len(ROLES):
        raise BackupError('Backup must include raw boot storage, both roots and DATA')
    seen, count, total = set(), 0, 0
    for component in components:
        if type(component) is not dict or set(component) != {'role', 'format', 'bytes', 'sha256', 'chunks'}:
            raise BackupError('Unexpected backup component fields')
        role = component['role']
        if not isinstance(role, str) or role not in ROLES or role in seen:
            raise BackupError('Missing, duplicate or unknown backup role')
        seen.add(role)
        if component['format'] != ('raw' if role == 'raw_boot' else 'pax'):
            raise BackupError('Unexpected backup component format')
        size = component['bytes']
        if type(size) is not int or not 0 < size <= MAX_BYTES or not _digest(component['sha256']):
            raise BackupError('Invalid backup size or component digest')
        chunks = component['chunks']
        if type(chunks) is not list or len(chunks) != (size + CHUNK_BYTES - 1) // CHUNK_BYTES:
            raise BackupError('Incomplete component chunk map')
        if not all(_digest(chunk) for chunk in chunks):
            raise BackupError('Invalid chunk digest')
        total += size
        count += len(chunks)
    if total > MAX_BYTES or count > MAX_CHUNKS or len(_encoded(manifest)) > MAX_MANIFEST_BYTES:
        raise BackupError('Backup exceeds transfer limits')
    return hashlib.sha256(_encoded(manifest)).hexdigest()


@contextmanager
def _directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise BackupError('Backup chunk directory must be absolute')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise BackupError('Backup directory must be private and owned')
        yield fd
    finally:
        os.close(fd)


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink)


def verify(manifest, expected_binding, chunk_directory):
    """Re-read every available chunk; missing chunks yield no success receipt.

    Retrying after more chunks arrive is safe: no stored progress assertion is
    trusted and every byte is hashed again. The transfer producer/receiver is
    separate. Chunk publication must be immutable and atomic. Memory use for
    payload reads is bounded independently of root or DATA size.
    """
    # Detach from caller-owned mutable dictionaries before checking/opening files.
    try:
        manifest = json.loads(_encoded(manifest))
        expected_binding = json.loads(_encoded(expected_binding))
    except (ValueError, TypeError) as error:
        raise BackupError('Invalid backup metadata') from error
    manifest_hash = validate_manifest(manifest, expected_binding)
    missing = []
    verified_bytes = 0
    components = []
    with _directory(chunk_directory) as directory:
        for component in manifest['components']:
            whole = hashlib.sha256()
            complete = True
            for index, expected in enumerate(component['chunks']):
                size = min(CHUNK_BYTES, component['bytes'] - index * CHUNK_BYTES)
                try:
                    fd = os.open(expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError:
                    missing.append(dict(role=component['role'], index=index, sha256=expected))
                    complete = False
                    continue
                try:
                    before = os.fstat(fd)
                    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or
                            before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600):
                        raise BackupError('Chunks must be private, owned, unlinked regular files')
                    if before.st_size != size:
                        raise BackupError('Chunk size differs from manifest')
                    chunk_hash = hashlib.sha256()
                    remaining = size
                    while remaining:
                        block = os.read(fd, min(READ_BYTES, remaining))
                        if not block:
                            raise BackupError('Chunk truncated during verification')
                        chunk_hash.update(block)
                        whole.update(block)
                        remaining -= len(block)
                    if os.read(fd, 1) or _fingerprint(before) != _fingerprint(os.fstat(fd)):
                        raise BackupError('Chunk changed during verification')
                    # Also catch a receiver replacing the directory entry while
                    # the verifier still holds the old, valid file descriptor.
                    if _fingerprint(before) != _fingerprint(os.stat(expected, dir_fd=directory, follow_symlinks=False)):
                        raise BackupError('Chunk replaced during verification')
                    if chunk_hash.hexdigest() != expected:
                        raise BackupError('Chunk digest mismatch')
                    verified_bytes += size
                finally:
                    os.close(fd)
            if complete and whole.hexdigest() != component['sha256']:
                raise BackupError('Whole component digest mismatch')
            components.append(dict(role=component['role'], transfer_verified=complete))
    result = dict(schema=1, protocol='storage-backup-transfer/v1',
                  backup_manifest_sha256=manifest_hash, binding=expected_binding,
                  status='incomplete' if missing else 'transfer_verified',
                  verified_bytes=verified_bytes, missing_chunks=missing, components=components,
                  source_consistency_verified=False, archive_metadata_verified=False,
                  restore_verified=False, migration_authorized=False)
    if not missing:
        result['transfer_receipt_sha256'] = hashlib.sha256(_encoded(result)).hexdigest()
    return result

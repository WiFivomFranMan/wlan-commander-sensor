"""The base image's own description: every file it ships, its packages and its /etc.

Written by build-image.py into the root just before mkfs, so it is covered by
root_sha256. A sensor compares its live root against it to find the owner's
changes (wc_userlayer); a new image's copy, shipped in its signed boot tree,
lets staging check fit and collisions before writing anything.
"""
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import tarfile

SHARE = 'usr/share/wc-unified'
MANIFEST = SHARE + '/base-manifest.json.gz'
ETC = SHARE + '/base-etc.tar.gz'
PACKAGES = SHARE + '/baseline-packages.json'
OWN = (MANIFEST, ETC, PACKAGES)
# Mount points, kernel filesystems, logs and caches: never part of the base's
# identity and never carried. /data is DATA's mount point; anything a build left
# under it is shadowed at boot.
VOLATILE = ('proc', 'sys', 'dev', 'run', 'tmp', 'data', 'boot/firmware', 'lost+found',
            'var/log', 'var/cache', 'var/tmp', 'var/lib/apt/lists')


def volatile(relative):
    return any(relative == v or relative.startswith(v + '/') for v in VOLATILE)


def digest(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def xattrs(path):
    """Stable encoded attributes, including ACLs/capabilities, without following links."""
    if not hasattr(os, 'listxattr'):
        if sys.platform.startswith('linux'):
            raise ValueError('Linux extended-attribute support is required')
        return {}  # Non-Linux inspection/test hosts may omit this Python API.
    return {name: base64.b64encode(os.getxattr(path, name, follow_symlinks=False)).decode('ascii')
            for name in sorted(os.listxattr(path, follow_symlinks=False))}


def describe(path, hashed=True):
    info = os.lstat(path)
    kind = 'l' if stat.S_ISLNK(info.st_mode) else 'd' if stat.S_ISDIR(info.st_mode) else \
        'f' if stat.S_ISREG(info.st_mode) else 'o'
    entry = [kind, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
             info.st_size if kind == 'f' else 0, info.st_mtime_ns]
    if kind == 'l':
        entry.append(os.readlink(path))
    elif kind == 'f':
        entry.append(digest(path) if hashed else None)
    else:
        entry.append(None)
    entry.append(xattrs(path))
    return entry


def walk(root):
    """(relative path, absolute path) for everything on the root, sorted."""
    root = Path(root)
    device = os.lstat(root).st_dev
    found = []
    for directory, names, files in os.walk(root):
        relative_dir = os.path.relpath(directory, root)
        relative_dir = '' if relative_dir == '.' else relative_dir
        # Never cross into another filesystem (DATA, bind-mounted assets, add-ons).
        names[:] = sorted(n for n in names if not volatile(os.path.join(relative_dir, n))
                          and os.lstat(os.path.join(directory, n)).st_dev == device)
        for name in sorted(names + files):
            relative = os.path.join(relative_dir, name)
            if volatile(relative) or relative in OWN:
                continue
            found.append((relative, os.path.join(directory, name)))
    return found


def generate(root):
    root = Path(root)
    entries = {relative: describe(path) for relative, path in walk(root)}
    return dict(schema=1, metadata_schema=1, entries=entries)


def require_metadata_description(value):
    if (not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] != 1
            or type(value.get('metadata_schema')) is not int
            or value['metadata_schema'] != 1 or not isinstance(value.get('entries'), dict)
            or any(not isinstance(entry, list) or len(entry) != 8 or not isinstance(entry[7], dict)
                   for entry in value['entries'].values())):
        raise ValueError('The candidate image lacks a complete owner extended-attribute description')


def verify_metadata(root, value):
    """Check actual image attributes; matching boot/root descriptions alone is insufficient."""
    require_metadata_description(value)
    root = Path(root)
    for relative, entry in value['entries'].items():
        if not isinstance(relative, str) or not safe(relative):
            raise ValueError('Unsafe base metadata path')
        # Descriptions never descend through symlink directories. Keep that
        # property when inspecting a mounted image rather than following a
        # crafted absolute link into the inspection host.
        if any((root/parent).is_symlink() for parent in PurePosixPath(relative).parents if str(parent) != '.'):
            raise ValueError('Symlinked base metadata ancestry: ' + relative)
        if xattrs(root/relative) != entry[7]:
            raise ValueError('Image extended attributes differ from its description: ' + relative)


def dpkg_installed(status_text):
    packages = {}
    for stanza in status_text.split('\n\n'):
        fields = dict(line.split(': ', 1) for line in stanza.splitlines() if ': ' in line and not line.startswith(' '))
        if fields.get('Status') == 'install ok installed' and 'Package' in fields:
            packages[fields['Package']] = fields.get('Version', '')
    return packages


def auto_installed(extended_states_text):
    auto = set()
    for stanza in extended_states_text.split('\n\n'):
        fields = dict(line.split(': ', 1) for line in stanza.splitlines() if ': ' in line)
        if fields.get('Auto-Installed') == '1' and 'Package' in fields:
            auto.add(fields['Package'])
    return auto


def packages(root):
    root = Path(root)
    installed = dpkg_installed((root/'var/lib/dpkg/status').read_text())
    extended = root/'var/lib/apt/extended_states'
    auto = auto_installed(extended.read_text()) if extended.exists() else set()
    return dict(schema=1, installed=installed, manual=sorted(set(installed) - auto))


def etc_archive(root):
    """Deterministic tar.gz of the pristine /etc: the 'old base' of a 3-way merge."""
    root = Path(root)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.PAX_FORMAT) as archive:
        for relative, path in walk(root):
            if not (relative == 'etc' or relative.startswith('etc/')):
                continue
            info = archive.gettarinfo(path, arcname=relative)
            info.uname = info.gname = ''
            if info.isreg():
                with open(path, 'rb') as stream:
                    archive.addfile(info, stream)
            elif info.isdir() or info.issym():
                archive.addfile(info)
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode='wb', mtime=0) as out:
        out.write(raw.getvalue())
    return data.getvalue()


def write(root):
    """Describe a finished root inside itself. Returns the manifest digest."""
    root = Path(root)
    (root/SHARE).mkdir(parents=True, exist_ok=True)
    for name in OWN:
        (root/name).unlink(missing_ok=True)
    (root/ETC).write_bytes(etc_archive(root))
    (root/PACKAGES).write_text(json.dumps(packages(root), indent=1, sort_keys=True) + '\n')
    body = gzip.compress(json.dumps(generate(root), sort_keys=True, separators=(',', ':')).encode(), mtime=0)
    (root/MANIFEST).write_bytes(body)
    for name in OWN:
        os.chmod(root/name, 0o644)
    return hashlib.sha256(body).hexdigest()


def load(path):
    return json.loads(gzip.decompress(Path(path).read_bytes()))


def load_packages(path):
    return json.loads(Path(path).read_text())


def etc_member(archive_bytes, relative):
    """Bytes of one file from the pristine /etc archive, or None."""
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive_bytes))) as archive:
        try:
            member = archive.getmember(relative)
        except KeyError:
            return None
        return archive.extractfile(member).read() if member.isreg() else None


def safe(relative):
    path = PurePosixPath(relative)
    return not path.is_absolute() and '..' not in path.parts and relative == path.as_posix()

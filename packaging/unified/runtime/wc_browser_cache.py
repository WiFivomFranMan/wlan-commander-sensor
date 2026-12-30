"""Verified USB-backed browser cache for boards that start from a USB stick; mounted read-only for kiosk."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

BUNDLE = Path('/usr/share/wc-kiosk/chromium.squashfs')
BASE = Path('/data/wc-kiosk-browser')


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify(directory, files):
    actual = {str(p.relative_to(directory)) for p in directory.rglob('*')
              if p.is_symlink() or not p.is_dir()}
    if actual != set(files):
        raise ValueError('Browser file set differs')
    for name, record in files.items():
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise ValueError('Invalid browser path')
        path = directory / name
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_gid != 0:
            raise ValueError('Browser file type or owner differs: ' + name)
        if stat.S_IMODE(metadata.st_mode) != record['mode'] or sha(path) != record['sha256']:
            raise ValueError('Browser content or mode differs: ' + name)
    if files.get('chrome-sandbox', {}).get('mode') != 0o4755:
        raise ValueError('Chromium sandbox helper permissions missing')
    for directory in [directory, *(p for p in directory.rglob('*') if p.is_dir())]:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o755:
            raise ValueError('Unsafe browser directory')


def prepare():
    if os.geteuid() != 0 or not os.path.ismount('/data'):
        raise ValueError('Root and mounted persistent DATA required')
    data = Path('/data').stat()
    if data.st_uid != 0 or data.st_mode & 0o022:
        raise ValueError('Unsafe DATA directory')
    proof = json.loads(BUNDLE.with_suffix('.json').read_text())
    digest = proof['sha256']
    if not re.fullmatch('[a-f0-9]{64}', digest) or sha(BUNDLE) != digest:
        raise ValueError('Browser bundle hash mismatch')
    BASE.mkdir(mode=0o700, exist_ok=True)
    info = BASE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Unsafe browser cache parent')
    cache = BASE / digest
    if cache.exists() or cache.is_symlink():
        if cache.is_symlink():
            raise ValueError('Browser cache must be a real directory')
        verify(cache, proof['files'])
    else:
        with tempfile.TemporaryDirectory(prefix='.prepare-', dir=BASE) as temp:
            staged = Path(temp) / 'files'
            with tempfile.TemporaryDirectory(prefix='wc-browser-source-', dir='/run') as source:
                subprocess.run(['mount', '-t', 'squashfs', '-o', 'loop,ro,nodev', str(BUNDLE), source], check=True)
                try:
                    verify(Path(source), proof['files'])
                    shutil.copytree(source, staged, symlinks=True)
                finally:
                    subprocess.run(['umount', source], check=True)
            verify(staged, proof['files'])
            os.sync()
            os.replace(staged, cache)
    current = BASE / 'current'
    if current.exists() or current.is_symlink():
        info = current.lstat()
        if not current.is_symlink() or info.st_uid != 0 or not re.fullmatch('[a-f0-9]{64}', os.readlink(current)):
            raise ValueError('Unsafe browser cache selector')
    temporary = BASE / '.current-next'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(digest)
    os.replace(temporary, current)
    os.sync()
    print('Verified all browser files and root-owned sandbox; USB cache ready', flush=True)


if __name__ == '__main__':
    prepare()

"""Read-only verification of frozen console sources and compiled local assets."""
import hashlib
import json
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent


def install(root):
    """Replace generated assets in a marked offline root, including stale hashes."""
    verify()
    root = Path(root).resolve()
    if root == Path('/') or not (root / '.wc-v2-offline-root').is_file():
        raise ValueError('Marked offline root required for console installation')
    destination = root / 'usr/share/wc-portal/console'
    if not destination.parent.resolve().is_relative_to(root):
        raise ValueError('Console destination escapes offline root')
    if destination.is_symlink():
        destination.unlink()
    elif destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(HERE / 'portal/console', destination)
    verify(destination)

def verify(directory=None):
    directory = Path(directory) if directory else HERE / 'portal/console'
    manifest = json.loads((directory / 'build-manifest.json').read_text())
    if manifest.get('schema') != 1 or not manifest.get('assets') or not manifest.get('inputs'):
        raise ValueError('Console build manifest is invalid')
    for base, records in [(HERE / 'console', manifest['inputs']), (directory, manifest['assets'])]:
        for name, expected in records.items():
            path = base / name
            if path.is_symlink() or not path.resolve().is_relative_to(base.resolve()):
                raise ValueError('Console manifest escapes its directory')
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError('Console build is stale or damaged: ' + name)
    if not {'package.json', 'package-lock.json', 'src/main.tsx', 'src/style.css'}.issubset(manifest['inputs']):
        raise ValueError('Console input provenance is incomplete')
    if set(manifest['assets']) != {str(p.relative_to(directory)) for p in directory.rglob('*') if p.is_file() and p.name != 'build-manifest.json'}:
        raise ValueError('Console contains unrecorded assets')
    return manifest

if __name__ == '__main__':
    verify()
    print('Console source and compiled-asset hashes: PASS')

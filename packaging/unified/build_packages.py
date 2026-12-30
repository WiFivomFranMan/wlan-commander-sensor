#!/usr/bin/env python3
"""Purge build-only packages from a marked offline root after its last compile.

Headers, static libraries, pkg-config data and build tools are needed only to
compile the RADIUS plugin, hostapd and friends against the image. They cost
the shipped root about 80 MiB. Before purging, prove that nothing left in the
root needs them: APT may remove nothing else, and every DT_NEEDED soname of
every remaining ELF file must still resolve to a file outside the purge set.
A build that starts from a finished image has to install again what it
compiles against.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

# Not make: freeradius-config depends on it (certificate bootstrap), which the
# APT simulation below caught on the first real root.
BUILD_ONLY = re.compile(r'.+-dev|.+-dev-bin|linux-libc-dev|libc-dev-bin|pkgconf|pkgconf-bin|pkg-config'
                        r'|native-architecture|girepository-tools|gcc(-\d+)?|cpp(-\d+)?|g\+\+(-\d+)?'
                        r'|binutils(-.+)?|dpkg-dev|build-essential'
                        # No runtime script needs setuptools: the generated ones
                        # use importlib.metadata, with pkg_resources (its own
                        # package) as the fallback. Not python3-wheel: python3-pip,
                        # installed by hand, depends on it.
                        r'|python3-setuptools')
RECEIPT = 'usr/share/doc/wc-build-packages/purged.json'


def installed(status_text):
    """Installed package names and versions from a dpkg status file."""
    packages = {}
    for stanza in status_text.split('\n\n'):
        fields = dict(line.split(': ', 1) for line in stanza.splitlines() if ': ' in line and not line.startswith(' '))
        if fields.get('Status') == 'install ok installed' and 'Package' in fields:
            packages[fields['Package']] = fields.get('Version', '')
    return packages


def build_only(status_text):
    return sorted(name for name in installed(status_text) if BUILD_ONLY.fullmatch(name))


def unresolved(needed, provided):
    """needed: {elf path: [soname]}; provided: sonames available after the purge."""
    return {path: sorted(set(names) - provided) for path, names in needed.items() if set(names) - provided}


# The image's APT keeps archives and lists on DATA, which an offline root lacks.
OFFLINE_APT = ['-o', 'Dir::Cache::archives=/var/cache/apt/archives/', '-o', 'Dir::State::lists=/var/lib/apt/lists/']


def simulate(root, args):
    output = subprocess.run(['chroot', str(root), 'apt-get', *OFFLINE_APT, '-s', *args], check=True,
                            capture_output=True, text=True).stdout
    return {line.split()[1] for line in output.splitlines() if line.startswith(('Purg ', 'Remv '))}


def owned_files(root, packages):
    files = set()
    for package in packages:
        listing = next(iter((root/'var/lib/dpkg/info').glob(package + '.list')), None) or \
            next(iter((root/'var/lib/dpkg/info').glob(package + ':*.list')), None)
        if listing:
            files.update(line for line in listing.read_text(errors='surrogateescape').splitlines() if line.startswith('/'))
    return files


def elf_needed(root, skip):
    """DT_NEEDED of every ELF file outside skip, read with the host readelf."""
    candidates = []
    for top in ('usr', 'opt', 'etc', 'srv', 'var/lib'):
        for directory, _, names in os.walk(root/top):
            for name in names:
                path = Path(directory)/name
                relative = '/' + str(path.relative_to(root))
                if relative in skip or path.is_symlink() or not path.is_file():
                    continue
                try:
                    with path.open('rb') as stream:
                        if stream.read(4) != b'\x7fELF':
                            continue
                except OSError:
                    continue
                candidates.append(path)
    needed = {}
    for start in range(0, len(candidates), 200):
        chunk = candidates[start:start + 200]
        output = subprocess.run(['readelf', '-d', '-W', *map(str, chunk)], capture_output=True, text=True).stdout
        current = None
        for line in output.splitlines():
            if line.startswith('File: '):
                current = '/' + str(Path(line[6:].strip()).relative_to(root))
            elif '(NEEDED)' in line and current:
                needed.setdefault(current, []).append(line.split('[', 1)[1].rstrip(']'))
        for path in chunk:
            needed.setdefault('/' + str(path.relative_to(root)), [])
    return needed


def purge(root, evidence=None):
    return purge_packages(root, build_only, RECEIPT, 'build packages', evidence)


def purge_packages(root, select, receipt_path, label, evidence=None):
    """Purge the packages select(status) returns, with the same APT and
    DT_NEEDED proof, and record a receipt under receipt_path."""
    root = Path(root).resolve()
    if root == Path('/') or not (root/'.wc-v2-offline-root').is_file():
        raise ValueError('Marked offline root required')
    status = (root/'var/lib/dpkg/status').read_text()
    versions = installed(status)
    targets = select(status)
    if not targets:
        return dict(purged=[])
    before = simulate(root, ['autoremove'])
    removal = simulate(root, ['purge', '--autoremove', *targets]) - before
    extra = sorted(removal - set(targets))
    # Only automatically installed leftovers that nothing kept depends on may
    # go with them. A manually installed package in the set depends on a
    # build package (freeradius-config depends on make) and stops the purge.
    automatic = set(subprocess.run(['chroot', str(root), 'apt-mark', 'showauto'], check=True,
                                   capture_output=True, text=True).stdout.split())
    blocked = [name for name in extra if name not in automatic]
    if blocked:
        raise ValueError(f'Purging {label} would also remove: ' + ', '.join(blocked))
    files = owned_files(root, removal)
    needed = elf_needed(root, files)
    provided = set()
    everything = set()
    for directory, _, names in os.walk(root):
        for name in names:
            everything.add(name)
            relative = '/' + str((Path(directory)/name).relative_to(root))
            if relative not in files:
                provided.add(name)
    # Firmware for other processors and optional plugins already name
    # libraries the image never had; only needs this purge breaks count.
    baseline = unresolved(needed, everything)
    after = unresolved(needed, provided)
    missing = {path: names for path, names in after.items() if names != baseline.get(path)}
    if missing:
        raise ValueError(f'Runtime files need sonames only {label} provide: ' + json.dumps(missing)[:2000])
    freed = sum((root/f.lstrip('/')).stat().st_size for f in files
                if (root/f.lstrip('/')).is_file() and not (root/f.lstrip('/')).is_symlink())
    subprocess.run(['chroot', str(root), '/usr/bin/env', 'DEBIAN_FRONTEND=noninteractive',
                    'apt-get', *OFFLINE_APT, 'purge', '-y', *sorted(removal)], check=True)
    remaining = select((root/'var/lib/dpkg/status').read_text())
    if remaining:
        raise ValueError(f'{label} remain: ' + ', '.join(remaining))
    record = dict(purged={name: versions.get(name, '') for name in sorted(removal)}, freed_bytes=freed,
                  runtime_elf_files=len(needed), runtime_needed_sonames=len({n for v in needed.values() for n in v}),
                  unresolved_before_and_after=baseline)
    receipt = root/receipt_path
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps(record, indent=2) + '\n')
    if evidence:
        Path(evidence).write_text(json.dumps(dict(record, needed=needed), indent=2) + '\n')
    return record


def validate(root):
    """Image gate: no build-only package may ship."""
    remaining = build_only((Path(root)/'var/lib/dpkg/status').read_text())
    if remaining:
        raise ValueError('build-only packages remain in the root (run build_packages.py): ' + ', '.join(remaining))
    # A real module, not python3-pkg-resources' vendored namespace directory.
    module = Path(root)/'usr/lib/python3/dist-packages/setuptools/__init__.py'
    if module.exists():
        raise ValueError('setuptools is still in the root without its package: ' + str(module.relative_to(root)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    print(json.dumps({k: v for k, v in purge(args.root, args.evidence).items() if k != 'needed'}, indent=2))

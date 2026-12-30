"""Keep Grafana and Prometheus out of the base image; they are an add-on.

The add-on bundle (build-monitoring-addon.py) is installed by the owner onto
DATA. A root derived from an image that still carried the Debian packages is
stripped here with the same APT and DT_NEEDED proof as the build packages,
keeping the grafana/prometheus system accounts (and their IDs, which own the
dashboard data an upgraded sensor keeps on DATA).
"""
import json
from pathlib import Path
import re
import shutil
import subprocess

import build_packages

PACKAGES = re.compile(r'grafana(-.+)?|prometheus|promtool')
RECEIPT = 'usr/share/doc/wc-monitoring-addon/removed.json'
ACCOUNTS = ('grafana', 'prometheus')
# Files that existed only to serve the packaged Grafana/Prometheus.
LEFTOVERS = ('usr/share/wc-kiosk/grafana-public.squashfs', 'usr/share/wc-kiosk/grafana-public.json',
             'etc/systemd/system/usr-share-grafana-public.mount', 'etc/systemd/system/grafana-server.service.d',
             'etc/systemd/system/grafana-server.service', 'etc/systemd/system/prometheus.service',
             'var/lib/grafana', 'var/log/grafana', 'etc/grafana', 'var/lib/prometheus', 'var/log/prometheus',
             'etc/prometheus', 'etc/default/prometheus', 'usr/share/wc-unified/monitoring', 'usr/share/grafana',
             'usr/share/prometheus')


def selected(status_text):
    return sorted(name for name in build_packages.installed(status_text) if PACKAGES.fullmatch(name))


def accounts(root):
    users = {line.split(':')[0]: line for line in (root/'etc/passwd').read_text().splitlines() if line}
    groups = {line.split(':')[0]: line for line in (root/'etc/group').read_text().splitlines() if line}
    return {name: (users.get(name), groups.get(name)) for name in ACCOUNTS}


def ensure_accounts(root, before):
    for name, (user, group) in before.items():
        now_user, now_group = accounts(root)[name]
        if group and not now_group:
            subprocess.run(['chroot', str(root), 'groupadd', '--system', '--gid', group.split(':')[2], name], check=True)
        if user and not now_user:
            fields = user.split(':')
            subprocess.run(['chroot', str(root), 'useradd', '--system', '--uid', fields[2], '--gid', fields[3],
                            '--home-dir', '/nonexistent', '--no-create-home', '--shell', '/usr/sbin/nologin', name], check=True)
        if not all(accounts(root)[name]):
            # A fresh root never had the packages: create the accounts once.
            if not accounts(root)[name][1]:
                subprocess.run(['chroot', str(root), 'groupadd', '--system', name], check=True)
            if not accounts(root)[name][0]:
                subprocess.run(['chroot', str(root), 'useradd', '--system', '--gid', name, '--home-dir', '/nonexistent',
                                '--no-create-home', '--shell', '/usr/sbin/nologin', name], check=True)


def strip_root(root, evidence=None):
    root = Path(root).resolve()
    before = accounts(root)
    record = build_packages.purge_packages(root, selected, RECEIPT, 'Grafana and Prometheus', evidence)
    removed = []
    for name in LEFTOVERS:
        path = root/name
        if path.is_symlink() or path.is_file():
            path.unlink(); removed.append(name)
        elif path.is_dir():
            shutil.rmtree(path); removed.append(name)
    for wants in (root/'etc/systemd/system').glob('*.wants'):
        for unit in ('grafana-server.service', 'prometheus.service', 'usr-share-grafana-public.mount'):
            link = wants/unit
            if link.is_symlink():
                link.unlink(); removed.append(str(link.relative_to(root)))
    ensure_accounts(root, before)
    record['leftovers_removed'] = removed
    receipt = root/RECEIPT
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps(record, indent=2) + '\n')
    return record


def validate(root):
    """Image gate: the base image ships neither package nor their leftovers."""
    root = Path(root)
    found = selected((root/'var/lib/dpkg/status').read_text())
    found += [name for name in LEFTOVERS if (root/name).exists() or (root/name).is_symlink()]
    if found:
        raise ValueError('Grafana/Prometheus belong in the monitoring add-on, not the image: ' + ', '.join(found))

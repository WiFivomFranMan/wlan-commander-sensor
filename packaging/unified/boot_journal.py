"""Give the image /var/log/journal, so the first restart after an update is not 90 s slower.

`armbian-ramlog` keeps /var/log in memory. When the card has no journal folder, journald makes one
in memory instead, and at shutdown ramlog moves it to the card and then runs `systemctl start
systemd-journald`. journald is ordered after ramlog, so that start waits for ramlog to finish
stopping while ramlog waits for the start, until systemd ends it after 90 s. From then on the
folder is on the card and ramlog only links to it, so every update brought back one slow restart:
142 s without the folder, 61 s with it.
"""
import os
from pathlib import Path

FOLDER = 'var/log/journal'
MODE = 0o2755   # as systemd's own tmpfiles.d sets it


def _journal_group(root):
    for line in (root / 'etc/group').read_text().splitlines():
        fields = line.split(':')
        if fields[0] == 'systemd-journal':
            return int(fields[2])
    raise ValueError('image has no systemd-journal group')


def install(root):
    root = Path(root)
    folder = root / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    os.chown(folder, -1, _journal_group(root))
    folder.chmod(MODE)
    validate(root)


def validate(root):
    root = Path(root)
    folder = root / FOLDER
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('image lacks /var/log/journal: the first restart after an update would take 90 s longer')
    info = folder.stat()
    if info.st_gid != _journal_group(root) or info.st_mode & 0o7777 != MODE:
        raise ValueError('/var/log/journal is not readable by the systemd-journal group')
    if any(folder.iterdir()):
        raise ValueError('image carries logs from another machine in /var/log/journal')

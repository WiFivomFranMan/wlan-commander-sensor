#!/usr/bin/env python3
"""Give the sensor its own network name back when nobody else has it.

A Wi-Fi access point sends a device's own multicasts back to it. avahi knows them by their source
address. When one comes back just after that address has gone (the link-local one goes as soon as the
network has given a better one), avahi takes it for another device and renames the sensor: WC-a7z-abcdef
became WC-a7z-abcdef-2, 4 ms after the change. From then on `<name>.local`, the app and
the setup guide point nowhere, until the next restart.

Run by wc-name.timer. It asks once, and changes nothing while the name is right. Another device that
really has the name keeps it.
"""
import re
import socket
import subprocess


def run(*command):
    return subprocess.run(command, capture_output=True, text=True, timeout=15)


def announced():
    """The name avahi announces now, or None while it does not run."""
    answer = run('busctl', 'call', 'org.freedesktop.Avahi', '/', 'org.freedesktop.Avahi.Server', 'GetHostName')
    match = re.fullmatch(r's "([^"]+)"\s*', answer.stdout)
    return match[1] if answer.returncode == 0 and match else None


def holder(name):
    """The addresses that answer for name.local. avahi waits 5 s for a name nobody has."""
    found = [run('avahi-resolve-host-name', option, name + '.local') for option in ('-4', '-6')]
    return {line.split()[1].split('%')[0] for answer in found for line in answer.stdout.splitlines() if len(line.split()) == 2}


def own_addresses():
    return set(re.findall(r'inet6? ([0-9a-f.:]+)', run('ip', '-o', 'address').stdout))


def keep(name=None):
    """Returns what was done, for the journal, or None."""
    name = name or socket.gethostname()
    now = announced()
    if now is None or not re.fullmatch(re.escape(name) + r'-\d+', now):
        return None
    others = holder(name) - own_addresses()
    if others:
        return f'another device has the name {name}; this sensor is {now}.local'
    done = run('avahi-set-host-name', name)
    if done.returncode:
        return f'the name {name} could not be taken back: {done.stderr.strip()[-200:]}'
    return f'took the name {name} back; it was {now}'


if __name__ == '__main__':
    try:
        said = keep()
    except (OSError, subprocess.SubprocessError) as error:
        # Never a failed service: on an update's trial that would send a good version back.
        said = f'stopped: {error}'
    if said:
        print('wc-name: ' + said, flush=True)

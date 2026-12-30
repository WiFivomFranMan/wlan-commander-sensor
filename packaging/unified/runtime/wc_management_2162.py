#!/usr/bin/python3
"""The management radio: the onboard Wi-Fi that carries the sensor's own link.

Boards without wired Ethernet (the Cubie A7Z) reach the network through an
onboard radio; their USB-C gadget reaches only the computer it is plugged into. That radio is never a capture resource: taking it
for a scan or capture would cut the session that asked for it. wc-board-setup
records its driver in /run/wc-board/management-driver for the verified board.

Credentials arrive the way a setup code does: an owner writes wc-wifi.txt on
CONFIGFS (readable only with the card or disk in hand), the first boot moves it
to /data/settings and deletes it from CONFIGFS, because it holds a secret. Only the
disk the sensor runs from is read, never a USB stick that is also named CONFIGFS.
"""
import os
from pathlib import Path
import re
import subprocess
import sys

DRIVERS = {'radxa-cubie-a7z': 'aic8800_fdrv', 'radxa-cubie-a7s': 'aic8800_fdrv'}
MARKER = Path('/run/wc-board/management-driver')
SETTINGS = Path('/data/settings/management-wifi.conf')
CARD_NAME = 'wc-wifi.txt'
PROBLEM_NAME = 'WC-WIFI-PROBLEM.TXT'
CARD_MOUNT = Path('/run/wc-management-card')


def driver(marker=MARKER):
    try:
        return marker.read_text().strip() or None
    except FileNotFoundError:
        return None


def _driver_of(device):
    link = device / 'driver'
    return link.resolve().name if link.exists() else None


def phys(sysfs=Path('/sys'), marker=MARKER):
    """Names of the phys that belong to the management radio."""
    name = driver(marker)
    if not name:
        return set()
    return {phy.name for phy in (sysfs / 'class/ieee80211').glob('phy*')
            if _driver_of(phy / 'device') == name}


def interfaces(sysfs=Path('/sys'), marker=MARKER):
    """Network interfaces carried by the management radio."""
    name = driver(marker)
    if not name:
        return set()
    return {iface.name for iface in (sysfs / 'class/net').iterdir()
            if (iface / 'phy80211').exists() and _driver_of(iface / 'device') == name}


def parse_card(contents):
    """'WLAN Commander Wi-Fi', 'SSID: <name>', optional 'Passphrase: <8-63>'."""
    # Text editors add a byte order mark and empty lines, and leave out the last line end.
    match = re.fullmatch(r'\ufeff?WLAN Commander Wi-Fi *\nSSID: ([^\n]{1,32})(?:\nPassphrase: ([^\n]{8,63}))?\s*',
                         contents)
    if not match:
        raise ValueError('it must be these lines and nothing else: "WLAN Commander Wi-Fi", "SSID: <name>" and '
                         '"Passphrase: <8 to 63 characters>" (left out for an open network)')
    ssid, passphrase = match.groups()
    if not (ssid + (passphrase or '')).isprintable():
        raise ValueError('the name or the passphrase has a character that cannot be printed')
    if '"' in (passphrase or ''):
        raise ValueError('the passphrase has a double quote (") in it, which this sensor cannot use')
    if len(ssid.encode()) > 32:
        raise ValueError('the network name is longer than 32 bytes')
    if len((passphrase or '').encode()) > 63:
        raise ValueError('the passphrase is longer than 63 bytes; letters such as ä and é count as two')
    for name, value in (('network name', ssid), ('passphrase', passphrase or '')):
        if value != value.strip():
            raise ValueError(f'the {name} starts or ends with a space, which cannot be seen in the file')
    return ssid, passphrase


def supplicant(ssid, passphrase):
    # A name with a quote in it goes in as hex. scan_ssid finds a hidden network. WPA2 comes first where a
    # network offers both: the Cubie's radio is known to work with it. WPA3 is for one that has no WPA2.
    name = ssid.encode().hex() if '"' in ssid else f'"{ssid}"'
    network = lambda *lines: ''.join(f'\t{line}\n' for line in (f'ssid={name}', 'scan_ssid=1', *lines))
    if passphrase:
        blocks = (network(f'psk="{passphrase}"', 'priority=1'),
                  network(f'psk="{passphrase}"', 'key_mgmt=SAE WPA-PSK-SHA256', 'ieee80211w=2'))
    else:
        blocks = (network('key_mgmt=NONE'),)
    return ('ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev\nupdate_config=0\n\n' +
            '\n'.join('network={\n' + block + '}\n' for block in blocks))


def import_card(run=subprocess.run, settings=SETTINGS, mount=CARD_MOUNT):
    """Move credentials from CONFIGFS to /data/settings; True if a card was imported."""
    import wc_identity
    device = wc_identity.own_card()
    if device is None:
        raise OSError('CONFIGFS of the disk this sensor runs from was not found')
    mount.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(['mount', '-t', 'vfat', '-o', 'rw,nosuid,nodev,noexec', device, str(mount)], check=True, timeout=20)
    try:
        card = mount / CARD_NAME
        if not card.exists():
            return False
        try:
            text = supplicant(*parse_card(card.read_text(encoding='utf-8')))
        except ValueError as error:
            # This sensor has no other network yet: the card is the one place its owner can look.
            reason = 'it is not plain UTF-8 text' if isinstance(error, UnicodeDecodeError) else error
            (mount / PROBLEM_NAME).write_text(
                f'The sensor did not use {CARD_NAME}: {reason}.\n\nCorrect the file and start the sensor again.\n',
                encoding='utf-8', newline='\r\n')
            raise
        (mount / PROBLEM_NAME).unlink(missing_ok=True)
        temporary = settings.with_name('.' + settings.name + '.new')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, settings)
        # FAT unlink only frees clusters: overwrite the passphrase first.
        size = card.stat().st_size
        with open(card, 'r+b') as stream:
            stream.write(bytes(size))
            stream.flush()
            os.fsync(stream.fileno())
        card.unlink()
        return True
    finally:
        run(['umount', str(mount)], check=True, timeout=20)


# The unit restarts this program after every end but this one (wc-management-wifi.service).
NOTHING_TO_DO = 78


def main():
    """wc-management-wifi: prepare the management link's supplicant, if any."""
    if os.geteuid() != 0:
        sys.exit('wc-management-wifi requires root')
    if not driver():
        sys.exit(NOTHING_TO_DO)
    try:
        import_card()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f'wc-management-wifi: {error}', file=sys.stderr)
    found = sorted(interfaces())
    if len(found) != 1:
        sys.exit(f'wc-management-wifi: expected one management interface, found {found}')
    if not SETTINGS.is_file():
        print('wc-management-wifi: no credentials; write wc-wifi.txt to CONFIGFS', file=sys.stderr)
        sys.exit(NOTHING_TO_DO)
    os.execv('/usr/sbin/wpa_supplicant', ['wpa_supplicant', '-i', found[0], '-D', 'nl80211',
                                          '-c', str(SETTINGS)])


if __name__ == '__main__':
    main()

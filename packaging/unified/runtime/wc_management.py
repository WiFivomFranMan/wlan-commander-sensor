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

The console's Wi-Fi page (wc_wifi) changes the network with the same text. wpa_supplicant always reads
ACTIVE, a link in /run: to SETTINGS, or for a few minutes to a network that is being tried. SETTINGS
changes only when the new one has been confirmed, so a power cut always brings back the old network.
"""
import os
from pathlib import Path
import re
import subprocess
import sys

DRIVERS = {'radxa-cubie-a7z': 'aic8800_fdrv', 'radxa-cubie-a7s': 'aic8800_fdrv'}
MARKER = Path('/run/wc-board/management-driver')
SETTINGS = Path('/data/settings/management-wifi.conf')
RUNTIME = Path('/run/wc-management-wifi')
ACTIVE = RUNTIME / 'active.conf'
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
    # A slip of the editor, and the sensor would never join. The console takes a space that is meant.
    for name, value in (('network name', ssid), ('passphrase', passphrase or '')):
        if value != value.strip():
            raise ValueError(f'the {name} starts or ends with a space, which cannot be seen in the file; remove it. If '
                             'it belongs there, connect the USB cable and choose the network in the console')
    check(ssid, passphrase)
    return ssid, passphrase


def check(ssid, passphrase):
    """Refuse what wpa_supplicant cannot use: it would not start at all with it in its file."""
    # Families and flags are several signs held together by one that is not printable itself.
    if not (ssid + (passphrase or '')).replace('\u200d', '').isprintable():
        raise ValueError('the name or the passphrase has a character that cannot be printed')
    if '"' in (passphrase or ''):
        raise ValueError('the passphrase has a double quote (") in it, which this sensor cannot use')
    if not 1 <= len(ssid.encode()) <= 32:
        raise ValueError('the network name is longer than 32 bytes' if ssid else 'the network name is empty')
    if passphrase is not None and not 8 <= len(passphrase.encode()) <= 63:
        raise ValueError('the passphrase must have 8 to 63 characters; letters with accents and signs count as two or more')


def supplicant(ssid, passphrase):
    # A name with a quote in it, or one that is no text at all, goes in as hex. scan_ssid finds a hidden network.
    # WPA2 comes first where a network offers both: the Cubie's radio is known to work with it. WPA3 is for one
    # that has no WPA2, and sae_pwe=2 for one that takes only its newer form. OWE is an open network that encrypts.
    raw = ssid if isinstance(ssid, bytes) else ssid.encode()
    try:
        plain = '"' not in raw.decode() and raw.decode().isprintable()
    except UnicodeDecodeError:
        plain = False
    name = f'"{raw.decode()}"' if plain else raw.hex()
    network = lambda *lines: ''.join(f'\t{line}\n' for line in (f'ssid={name}', 'scan_ssid=1', *lines))
    if passphrase:
        blocks = (network(f'psk="{passphrase}"', 'priority=1'),
                  network(f'psk="{passphrase}"', 'key_mgmt=SAE WPA-PSK-SHA256', 'ieee80211w=2'))
    else:
        blocks = (network('key_mgmt=NONE', 'priority=1'), network('key_mgmt=OWE', 'ieee80211w=2'))
    return HEADER + '\n' + '\n'.join('network={\n' + block + '}\n' for block in blocks)


HEADER = 'ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev\nupdate_config=0\nsae_pwe=2\n'


def saved(settings=None):
    """(name as bytes, has a passphrase) of the saved network, or None. Never the passphrase."""
    try:
        text = (settings or SETTINGS).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    name = re.search(r'^\s*ssid=(?:"(.*)"|([0-9a-fA-F]+))\s*$', text, re.M)
    if not name:
        return None
    return (name[1].encode() if name[1] is not None else bytes.fromhex(name[2])), bool(re.search(r'^\s*psk=', text, re.M))


def select(conf=None):
    """Have wpa_supplicant read `conf`, or the saved network, the next time it reads its file."""
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    if conf is None:
        conf = SETTINGS
        if not SETTINGS.is_file():
            # No network at all: it still has to run, because the Wi-Fi page asks it what is in range.
            conf = RUNTIME / 'no-network.conf'
            conf.write_text(HEADER)
    link = RUNTIME / 'active.new'
    link.unlink(missing_ok=True)
    link.symlink_to(conf)
    os.replace(link, ACTIVE)


def save(text, settings=None):
    """The one place that changes the saved network. On the card before it returns."""
    settings = settings or SETTINGS
    temporary = settings.with_name('.' + settings.name + '.new')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, settings)
    written(settings.parent)


def forget(settings=None):
    settings = settings or SETTINGS
    settings.unlink(missing_ok=True)
    written(settings.parent)


def written(folder):
    # The rename has to survive a power cut too, not only what is in the file.
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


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
        save(text, settings)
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
        if import_card():
            select()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f'wc-management-wifi: {error}', file=sys.stderr)
    found = sorted(interfaces())
    if len(found) != 1:
        sys.exit(f'wc-management-wifi: expected one management interface, found {found}')
    if not SETTINGS.is_file():
        print('wc-management-wifi: no network yet; choose one in the console, or write wc-wifi.txt to CONFIGFS', file=sys.stderr)
    # Restarted in the middle of a change: go on with the network that is being tried. wc_wifi ends it.
    if not ACTIVE.exists() or ACTIVE.resolve().parent != RUNTIME.resolve() or ACTIVE.resolve().name == 'no-network.conf':
        select()
    os.execv('/usr/sbin/wpa_supplicant', ['wpa_supplicant', '-i', found[0], '-D', 'nl80211',
                                          '-c', str(ACTIVE)])


if __name__ == '__main__':
    main()

"""Persistent first-boot credentials and one-time Commander enrollment.

This module is deliberately independent of the active A/B root. Only a factory
seed marker, an upgraded device still using the published password, or an owner's
WC-RESET folder on the card enters setup mode. A trial, rollback, or ordinary
reboot never generates new secrets.
"""
import base64
from contextlib import contextmanager
import ctypes
import fcntl
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time

DATA = Path('/data/identity')
SETTINGS = Path('/data/settings')
SETUP = DATA / 'wc-setup.json'
SECRETS = DATA / 'wc-setup-secrets.json'
FACTORY = DATA / 'wc-factory-login'
SHADOW = Path('/etc/shadow')
PERSISTENT_SHADOW = SETTINGS / 'login-shadow'
SETUP_NAME = 'WC-SETUP.TXT'
SEED_NAME = 'WC-SEED.TXT'
RESET_NAME = 'WC-RESET'
CARD_MOUNT = Path('/run/wc-setup-card')
# /etc/issue.d has a link to it, so the login prompts on a screen and a serial console show it.
ISSUE = Path('/run/wc-setup/issue')
# usb0, as 20-usb0.network sets it up.
USB_ADDRESS, USB_NETWORK = '198.18.42.1', ipaddress.ip_network('198.18.42.0/24')
# Why wc_first_config did not use the settings on the card, at this start only.
CONFIG_REFUSED = Path('/run/wc-first-config/refused')
# These refuse to run while setup is pending, so a card reset holds them back at that start.
SETUP_WAITERS = ('wc-radius-autostart.service', 'wc-console-boot.service', 'wc-automation.service')


def atomic(path, contents, mode=0o600, *, gid=None):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        if gid is not None:
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w') as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # The rename itself must survive a power cut, not only the data.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def account_line(shadow=None):
    lines = [line for line in Path(shadow or SHADOW).read_text().splitlines() if line.startswith('wlanpi:')]
    if len(lines) != 1 or len(lines[0].split(':')) != 9:
        raise ValueError('expected exactly one wlanpi shadow entry')
    return lines[0]


def password_matches(password, line):
    encoded = line.split(':', 2)[1].encode()
    if not encoded or encoded.startswith((b'!', b'*')):
        return False
    library = ctypes.CDLL('libcrypt.so.1')
    library.crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    library.crypt.restype = ctypes.c_char_p
    result = library.crypt(password.encode(), encoded)
    return result is not None and hmac.compare_digest(result, encoded)


def set_password(password, run=subprocess.run, shadow=None, persistent=None):
    if not isinstance(password, str) or not 8 <= len(password) <= 128 or any(
        char in password for char in ('\n', '\r', '\0', ':')
    ):
        raise ValueError('password must be 8–128 characters without colon or line break')
    run(['chpasswd'], input='wlanpi:' + password + '\n', text=True,
        check=True, capture_output=True, timeout=45)
    atomic(persistent or PERSISTENT_SHADOW, account_line(shadow) + '\n')


def new_secret():
    return base64.b32encode(secrets.token_bytes(16)).decode().rstrip('=')


def read_state():
    if not SETUP.exists():
        return {'mode': 'unknown'}
    state = json.loads(SETUP.read_text())
    if state.get('mode') not in ('setup', 'configured'):
        raise ValueError('invalid setup state')
    return state


def setup_code():
    state = read_state()
    if state['mode'] != 'setup' or not SECRETS.exists():
        return None
    return json.loads(SECRETS.read_text())['code']


def initial_password():
    state = read_state()
    if state['mode'] != 'setup' or not SECRETS.exists():
        return None
    return json.loads(SECRETS.read_text())['initial_password']


def verify_code(code):
    expected = setup_code()
    # Screens show the code in groups; what separates them is not part of it.
    return bool(expected and isinstance(code, str) and
                hmac.compare_digest(re.sub(r'[\s-]', '', code).upper().encode(), expected.encode()))


def claim_with_code(code, password=None):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(DATA / 'wc-claim.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if not verify_code(code):
            raise ValueError('invalid or expired setup code')
        current_password = initial_password()
        after_reset = read_state().get('card_reset') is True
        if password is not None:
            set_password(password)
        atomic(SETUP, json.dumps({'mode': 'configured', 'configured_at': int(time.time())}) + '\n')
        SECRETS.unlink(missing_ok=True)
        FACTORY.unlink(missing_ok=True)
        _tell_consoles()
        try:
            _remove_setup_card()
        except (OSError, subprocess.SubprocessError):
            # The code is already invalid; try to remove the stale copy next boot.
            atomic(DATA / 'wc-setup-card-cleanup', 'pending\n')
        if after_reset:
            _start_setup_waiters()
        return {'mode': 'configured', 'initial_password': current_password if password is None else None}
    finally:
        os.close(descriptor)


def over_usb(client, run=subprocess.run):
    """True when `client` is the computer or phone on the sensor's own USB cable.

    Its address is no proof: another network can use the same ones, or offer a route to them. So the
    answers have to leave by usb0. Whoever is elsewhere never got them, and has no connection to ask on.
    20-usb0.network keeps other networks from changing that route.
    """
    try:
        if ipaddress.ip_address(client) not in USB_NETWORK:
            return False
        route = run(['ip', '-j', 'route', 'get', client, 'from', USB_ADDRESS], check=True, capture_output=True,
                    text=True, timeout=5).stdout
        return json.loads(route)[0].get('dev') == 'usb0'
    except (OSError, ValueError, LookupError, AttributeError, subprocess.SubprocessError):
        return False


def configure_with_code(code, password):
    return claim_with_code(code, password)


def _refused_settings():
    """What to tell the owner when the settings they put on the card were not used, or ''."""
    try:
        reason = CONFIG_REFUSED.read_text(encoding='utf-8').strip()
    except (OSError, ValueError):
        return ''
    return f'The settings on the card (WC-CONF.TXT) were not used: {reason}.\nMake them on the web page after setup.\n\n'


def _tell_consoles():
    """Show the setup code above the login prompts while setup is pending, and take it away after.

    Whoever sees the screen can also take the card, so this gives away nothing new. It never fails
    its caller: a sensor without a screen loses nothing.
    """
    try:
        code = setup_code()
        if not code and not ISSUE.exists():
            return
        # Starts on an empty screen. To agetty a backslash starts a command: \n is the sensor's name.
        text = '\033[H\033[2J\n WLAN Commander sensor \\n\n\n'
        if code:
            text += (' ' + _refused_settings().replace('\\', '/').replace('\n', '\n ') +
                     'This sensor is not set up yet. Open one of these addresses in a browser,\n'
                     ' on the same network or over USB, and enter the code:\n\n'
                     '   https://\\n.local/\n   https://\\4{eth0}/\n\n   ' +
                     ' '.join((code[:9], code[9:18], code[18:])) + '\n\n')
        atomic(ISSUE, text)
        subprocess.run(['agetty', '--reload'], timeout=20)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f'wc-identity: the consoles do not show the setup code: {error}', file=sys.stderr)


def _start_setup_waiters():
    """Start what the owner had turned on and a card reset held back; never fail the claim."""
    try:
        units = [unit for unit in SETUP_WAITERS
                 if subprocess.run(['systemctl', 'is-enabled', '--quiet', unit], timeout=20).returncode == 0]
        if units:
            subprocess.run(['systemctl', '--no-block', 'start', *units], timeout=20)
    except (OSError, subprocess.SubprocessError) as error:
        print(f'wc-identity: restart the sensor to start its services: {error}', file=sys.stderr)


def _written(*files):
    """A power cut soon after a file was made leaves it there and empty, unless it was synced."""
    return all(file.is_file() and file.stat().st_size for file in files)


def _tls_identity(run=subprocess.run):
    import wc_certificates
    directory = DATA / 'tls'
    key, cert, live = directory / 'key.pem', directory / 'cert.pem', directory / 'live'
    in_use = live if live.is_symlink() else directory
    if not _written(in_use / 'key.pem', in_use / 'cert.pem'):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        hostname = os.uname().nodename.split('.')[0]
        with tempfile.TemporaryDirectory() as temporary:
            made = Path(temporary)
            run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-nodes',
                 '-days', '3650', '-keyout', str(made / 'key.pem'), '-out', str(made / 'cert.pem'),
                 # A subject takes 64 characters and a host name may have 63; browsers read the name below it.
                 '-subj', '/CN=' + (hostname + '.local')[:64],
                 '-addext', 'subjectAltName=DNS:' + hostname + '.local'],
                check=True, capture_output=True, timeout=30)
            live.unlink(missing_ok=True)
            atomic(key, (made / 'key.pem').read_text())
            atomic(cert, (made / 'cert.pem').read_text(), 0o644)
    wc_certificates.ROOT = directory
    wc_certificates.bootstrap()
    return cert


def _fingerprint(cert):
    from hashlib import sha256
    import ssl
    cert = Path(cert)
    if cert == DATA / 'tls/cert.pem' and (DATA / 'tls/live/cert.pem').is_file():
        cert = DATA / 'tls/live/cert.pem'
    # Active files may contain a leaf followed by its intermediate chain.
    pem = cert.read_text().split('-----END CERTIFICATE-----', 1)[0] + '-----END CERTIFICATE-----\n'
    der = ssl.PEM_cert_to_DER_cert(pem)
    return sha256(der).hexdigest().upper()


def own_card():
    """CONFIGFS of the disk this sensor runs from, or None on another layout.

    /dev/disk/by-label/CONFIGFS can be any disk with that label: a USB stick took the name from the
    card in a test. A stick must not be able to ask for a password reset, receive the new code, add
    an SSH key (wc_first_config) or choose the Wi-Fi network (wc_management).
    """
    try:
        found = subprocess.run(['findmnt', '-n', '-o', 'SOURCE', '/data'], check=True,
                               capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    sources = {os.path.realpath(line.strip()) for line in found.splitlines() if line.strip()}
    match = re.fullmatch(r'(/dev/(?:mmcblk[0-9]+p|sd[a-z]))7', sources.pop()) if len(sources) == 1 else None
    return match[1] + '1' if match else None


@contextmanager
def _card(options):
    mount = CARD_MOUNT
    mount.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.run(['mount', '-t', 'vfat', '-o', options + ',nosuid,nodev,noexec',
                    own_card() or '/dev/disk/by-label/CONFIGFS', str(mount)], check=True, timeout=20)
    try:
        yield mount
    finally:
        subprocess.run(['umount', str(mount)], check=True, timeout=20)


def _write_setup_card(code, fingerprint, note=''):
    with _card('rw') as mount:
        # A request is used up by the code it asked for, a first setup's included.
        _clear_reset_request(mount)
        atomic(mount / SETUP_NAME,
               'WLAN Commander setup\n\n' + note + 'Code: ' + code +
               '\nCertificate SHA-256: ' + fingerprint +
               '\n\nOpen https://' + os.uname().nodename.split('.')[0] + '.local/ in a browser on the same network,'
               '\nor pair in the WLAN Commander app.\n',
               mode=0o600)


def _remove_setup_card():
    with _card('rw') as mount:
        (mount / SETUP_NAME).unlink(missing_ok=True)
        (mount / SEED_NAME).unlink(missing_ok=True)
    (DATA / 'wc-setup-card-cleanup').unlink(missing_ok=True)


def _card_names(device):
    """File and folder names in the root directory of a CONFIGFS volume, read without mounting it.

    This runs at every start, and the updater refuses to work on a CONFIGFS that is mounted.
    FAT12 and FAT16 only, which is what the images and the Cubie installer make. Long names are
    left out: WC-RESET is a short name on every computer.
    """
    with open(device, 'rb') as disk:
        boot = disk.read(512)
        if len(boot) != 512 or boot[510:] != b'\x55\xaa':
            raise ValueError('CONFIGFS is not a FAT volume')
        sector, _, reserved, fats, entries = struct.unpack_from('<HBHBH', boot, 11)
        if sector not in (512, 4096) or not entries:
            raise ValueError('CONFIGFS is not FAT12 or FAT16')
        disk.seek((reserved + fats * struct.unpack_from('<H', boot, 22)[0]) * sector)
        table = disk.read(entries * 32)
    names, label = [], boot[43:54]
    for entry in (table[at:at + 32] for at in range(0, len(table) - 31, 32)):
        if entry[0] == 0:
            break
        if entry[0] == 0xe5 or entry[11] & 0x0f == 0x0f:   # deleted, or part of a long name
            continue
        if entry[11] & 0x08:
            label = entry[:11]
            continue
        name, extension = (part.decode('ascii', 'replace').rstrip() for part in (entry[:8], entry[8:11]))
        names.append(name + ('.' + extension if extension else ''))
    if label.rstrip() != b'CONFIGFS':
        raise ValueError('not a CONFIGFS volume')
    return names


def _is_reset_request(name):
    return name.upper().split('.')[0] == RESET_NAME


def _clear_reset_request(mount):
    for item in list(mount.iterdir()):
        if _is_reset_request(item.name):
            shutil.rmtree(item) if item.is_dir() else item.unlink()


def _reset_from_card():
    """Return to setup mode when the owner put a WC-RESET folder on this sensor's own card.

    Whoever can write the card can already replace the login on it, so the request needs no secret.
    The new code is on the card, the panel and direct USB, as it is for a first setup.

    The request is gone from the card before anything else changes, so it works once. A power cut
    after that leaves either the old password or the new code working. The setup record is replaced,
    never removed: a sensor without one would accept the first-boot bundle again.
    """
    device = own_card()
    if device is None or not any(map(_is_reset_request, _card_names(device))):
        return False
    code, password = new_secret(), new_secret()
    _write_setup_card(code, _fingerprint(DATA / 'tls/cert.pem'))
    if any(map(_is_reset_request, _card_names(device))):
        _remove_setup_card()
        raise OSError('the WC-RESET request could not be deleted from the card')
    atomic(SECRETS, json.dumps({'code': code, 'initial_password': password}) + '\n')
    atomic(SETUP, json.dumps({'mode': 'setup', 'created_at': int(time.time()), 'card_reset': True}) + '\n')
    (DATA / 'wc-setup-card-cleanup').unlink(missing_ok=True)
    set_password(password)
    return True


def parse_preprovisioned_code(contents):
    # Text editors add a byte order mark, spaces or empty lines, and leave out the last line end.
    match = re.fullmatch(r'\ufeff?\s*WLAN Commander setup seed\s+Code:\s*([A-Z2-7]{26})\s*', contents)
    if not match:
        raise ValueError('invalid preprovisioned setup code on CONFIGFS')
    return match.group(1)


def _preprovisioned_code():
    """Use a per-card code recorded at flash time, if one was provided.

    The file is accessible only by physically reading the card. One that cannot be read raises
    ValueError, and the owner has to be told about any other code.
    """
    with _card('ro') as mount:
        seed = mount / SEED_NAME
        if not seed.exists():
            return None
        return parse_preprovisioned_code(seed.read_text(encoding='utf-8'))


def initialize():
    if os.geteuid() != 0:
        raise PermissionError('root required')
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    _tls_identity()
    if SETUP.exists():
        if (DATA / 'wc-setup-card-cleanup').exists():
            try:
                _remove_setup_card()
            except (OSError, subprocess.SubprocessError):
                # Card cleanup can retry next boot; a claimed device must
                # never lose SSH and web access because its FAT mount failed.
                pass
        try:
            if _reset_from_card():
                print('wc-identity: the card asked for a password reset; set the sensor up again', file=sys.stderr)
        except (OSError, ValueError, struct.error, subprocess.SubprocessError) as error:
            # The same rule: whatever is wrong with the card, the sensor starts.
            print(f'wc-identity: no password reset from the card: {error}', file=sys.stderr)
        try:
            temporary = initial_password()
            if temporary and not password_matches(temporary, account_line()):
                set_password(temporary)     # a power cut in the middle of a reset left the old one valid
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f'wc-identity: the password in use before the reset may still work: {error}', file=sys.stderr)
        return read_state()
    fresh = FACTORY.exists()
    if not fresh and not password_matches('wlanpi', account_line()):
        state = {'mode': 'configured', 'configured_at': int(time.time()),
                 'preserved_existing_login': True}
        atomic(SETUP, json.dumps(state) + '\n')
        return state
    password = new_secret()
    note = _refused_settings()
    try:
        code = _preprovisioned_code() if fresh else None
    except ValueError as error:
        # Stopping here left a sensor that no network could find, with the image's published
        # password still valid on its consoles.
        code, note = None, note + SEED_NAME + ' on this card could not be read. Use this code instead.\n\n'
        print(f'wc-identity: {error}; the sensor made its own code', file=sys.stderr)
    if code is None:
        code = new_secret()
    # Save the recovery path before replacing the published password. Refuse to
    # rotate if the readable card cannot be prepared on a headless board.
    fingerprint = _fingerprint(DATA / 'tls/cert.pem')
    _write_setup_card(code, fingerprint, note)
    atomic(SECRETS, json.dumps({'code': code, 'initial_password': password}) + '\n')
    set_password(password)
    state = {'mode': 'setup', 'created_at': int(time.time())}
    atomic(SETUP, json.dumps(state) + '\n')
    FACTORY.unlink(missing_ok=True)
    return state


if __name__ == '__main__':
    result = initialize()
    _tell_consoles()
    print(json.dumps(result))

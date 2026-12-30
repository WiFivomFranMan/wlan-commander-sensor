"""The first-boot config bundle (`wc-config/1`): one schema for the builder and the sensor.

The builder validates a request with `validate()` before writing anything, and the
sensor runs the same `validate()` on what it finds on CONFIGFS. Keeping one copy is the
point: a field the builder accepts and the sensor refuses (or the reverse) would only
show up on a unit in someone's hand.

What a bundle may do is a closed list. There are no hooks, scripts, file paths, unit
names, apt sources or URLs in the schema, and unknown keys are refused rather than
ignored, so a later field cannot be smuggled past an older sensor.

Authority: a bundle is NOT signed. It is honoured for the same reason the existing
WC-SEED.TXT and wc-wifi.txt card files are: whoever can write CONFIGFS before the first
boot holds the card and is the owner. The bundle only ever acts on a pristine unit (see
runtime/wc_first_config.py) and is deleted after use. Packages are the exception that
proves the rule: their bytes must match a catalogue signed by the release key.
"""
import hashlib
import json
import re

SCHEMA = 'wc-config/1'
CONF_NAME = 'WC-CONF.TXT'
PKGS_NAME = 'WC-PKGS.TAR'
RESULT_NAME = 'WC-CONF.RES'
SEED_NAME = 'WC-SEED.TXT'        # existing contract: wc_identity._preprovisioned_code
WIFI_NAME = 'wc-wifi.txt'        # existing contract: wc_management.import_card
CONF_LIMIT = 64 * 1024
CATALOGUE_SCHEMA = 'wc-catalogue/1'
CATALOGUE_LIMIT = 256 * 1024

# Board ids as packaging/unified/contract.py names them. The factory image starts the
# first group; the others ship as separate images or installers.
FACTORY_BOARDS = ('nanopi-zero2', 'raspberry-pi-4', 'raspberry-pi-5', 'wlanpi-go', 'wlanpi-pro', 'raspberry-pi-cm4',
                  'radxa-dragon-q8b')
KNOWN_BOARDS = FACTORY_BOARDS + ('radxa-cubie-a7z', 'radxa-cubie-a7s')
# Boards whose management link is a radio (wc_management.DRIVERS). Wi-Fi credentials
# for any other board would be silently unused, so the builder refuses them.
MANAGEMENT_WIFI_BOARDS = ('radxa-cubie-a7z', 'radxa-cubie-a7s')

FIELDS = {'schema', 'release', 'boards', 'hostname', 'timezone', 'regulatory_country',
          'ssh_authorized_keys', 'packages', 'disable_onboard_bluetooth', 'integrity'}
RELEASE = re.compile(r'(?:2|2[7-9]|[3-9][0-9])\.[0-9]{1,4}\.[0-9]{1,6}')      # contract.RELEASE
HOSTNAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')   # wc-board-setup's rule, RFC 1123 label
TIMEZONE = re.compile(r'[A-Za-z][A-Za-z0-9_+-]{0,31}(?:/[A-Za-z0-9_+-]{1,32}){0,2}')
COUNTRY = re.compile(r'[A-Z]{2}')                     # wc_settings regdomain.conf, minus '00'
SSH_TYPES = ('ssh-ed25519', 'ecdsa-sha2-nistp256', 'ecdsa-sha2-nistp384', 'ecdsa-sha2-nistp521',
             'sk-ssh-ed25519@openssh.com', 'sk-ecdsa-sha2-nistp256@openssh.com', 'ssh-rsa')
SSH_KEY = re.compile(r'(\S+) ([A-Za-z0-9+/]{40,12000}={0,2})(?: ([\x20-\x7e]{1,100}))?')
PACKAGE_NAME = re.compile(r'[a-z0-9][a-z0-9+.-]{1,62}')
PACKAGE_VERSION = re.compile(r'[A-Za-z0-9.+~:-]{1,64}')
SHA256 = re.compile(r'[0-9a-f]{64}')
SETUP_CODE = re.compile(r'[A-Z2-7]{26}')


class BundleError(ValueError):
    pass


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True) + '\n').encode()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BundleError('duplicate field ' + key)
        result[key] = value
    return result


def body_digest(value):
    return hashlib.sha256(canonical({k: v for k, v in value.items() if k != 'integrity'})).hexdigest()


def _ssh_key(line):
    if type(line) is not str:
        raise BundleError('SSH keys must be strings')
    match = SSH_KEY.fullmatch(line)
    if not match or match[1] not in SSH_TYPES:
        raise BundleError('SSH key must be "<type> <base64> [comment]" with no options; '
                          'allowed types: ' + ', '.join(SSH_TYPES))
    if match[1] == 'ssh-rsa' and len(match[2]) < 500:
        raise BundleError('RSA SSH keys must be at least 3072 bits')
    return line


def validate(value):
    """Return the bundle if it is exactly a wc-config/1 document, else raise."""
    if type(value) is not dict:
        raise BundleError('bundle must be a JSON object')
    unknown = set(value) - FIELDS
    if unknown:
        raise BundleError('unknown bundle fields: ' + ', '.join(sorted(unknown)))
    for required in ('schema', 'release', 'boards', 'integrity'):
        if required not in value:
            raise BundleError('missing ' + required)
    if value['schema'] != SCHEMA:
        raise BundleError('unsupported bundle schema')
    if type(value['release']) is not str or not RELEASE.fullmatch(value['release']):
        raise BundleError('invalid release')
    boards = value['boards']
    if (type(boards) is not list or not boards or len(set(boards)) != len(boards)
            or any(b not in KNOWN_BOARDS for b in boards)):
        raise BundleError('boards must be a non-empty list of known board ids')
    if 'hostname' in value and (type(value['hostname']) is not str or not HOSTNAME.fullmatch(value['hostname'])):
        raise BundleError('hostname must be one RFC 1123 label of letters, digits and hyphens')
    if 'timezone' in value and (type(value['timezone']) is not str or not TIMEZONE.fullmatch(value['timezone'])
                                or '..' in value['timezone']):
        raise BundleError('invalid timezone name')
    if 'regulatory_country' in value and (type(value['regulatory_country']) is not str
                                          or not COUNTRY.fullmatch(value['regulatory_country'])):
        raise BundleError('regulatory_country must be an ISO 3166 alpha-2 code')
    if 'disable_onboard_bluetooth' in value and type(value['disable_onboard_bluetooth']) is not bool:
        raise BundleError('disable_onboard_bluetooth must be a boolean')
    keys = value.get('ssh_authorized_keys', [])
    if type(keys) is not list or len(keys) > 16 or len(set(keys)) != len(keys):
        raise BundleError('at most 16 distinct SSH keys')
    for key in keys:
        _ssh_key(key)
    packages = value.get('packages', [])
    if type(packages) is not list or len(packages) > 32:
        raise BundleError('at most 32 packages')
    names = set()
    for item in packages:
        if type(item) is not dict or set(item) != {'name', 'version', 'sha256'}:
            raise BundleError('package entries are exactly {name, version, sha256}')
        if (type(item['name']) is not str or not PACKAGE_NAME.fullmatch(item['name'])
                or type(item['version']) is not str or not PACKAGE_VERSION.fullmatch(item['version'])
                or type(item['sha256']) is not str or not SHA256.fullmatch(item['sha256'])):
            raise BundleError('invalid package entry')
        if item['name'] in names:
            raise BundleError('package listed twice: ' + item['name'])
        names.add(item['name'])
    integrity = value['integrity']
    if type(integrity) is not dict or set(integrity) != {'sha256'} or integrity['sha256'] != body_digest(value):
        # Not authentication: it catches a truncated copy or a hand edit that forgot
        # to recompute, so a half-written card is refused instead of half-applied.
        raise BundleError('bundle integrity digest does not match its contents')
    return value


def load(data):
    if type(data) is not bytes or not 0 < len(data) <= CONF_LIMIT:
        raise BundleError('bundle must be 1 byte to 64 KiB')
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise BundleError('bundle is not UTF-8 JSON') from error
    return validate(value)


def seal(value):
    """Add the integrity digest and return canonical bytes after validating."""
    value = dict(value)
    value.pop('integrity', None)
    value['integrity'] = {'sha256': body_digest(value)}
    validate(value)
    return canonical(value)


# Existing card files: written byte-for-byte in the formats their consumers parse today.
def seed_file(code):
    if type(code) is not str or not SETUP_CODE.fullmatch(code):
        raise BundleError('setup code must be 26 base32 characters')
    return ('WLAN Commander setup seed\nCode: ' + code + '\n').encode()


def wifi_file(ssid, passphrase=None):
    for item in (ssid, passphrase or ''):
        if type(item) is not str or any(c in item for c in '"\\\n') or not item.isprintable():
            raise BundleError('Wi-Fi values must be printable with no quotes, backslashes or newlines')
    if not 1 <= len(ssid.encode()) <= 32 or not 1 <= len(ssid) <= 32:
        raise BundleError('SSID must be 1-32 bytes')
    if passphrase is not None and not 8 <= len(passphrase) <= 63:
        raise BundleError('passphrase must be 8-63 characters')
    text = 'WLAN Commander Wi-Fi\nSSID: ' + ssid + '\n'
    if passphrase:
        text += 'Passphrase: ' + passphrase + '\n'
    return text.encode()


# Release-signed package catalogue ------------------------------------------------------
def validate_catalogue(value, release):
    if type(value) is not dict or set(value) != {'schema', 'release', 'packages'}:
        raise BundleError('invalid catalogue fields')
    if value['schema'] != CATALOGUE_SCHEMA or value['release'] != release:
        raise BundleError('catalogue is for another schema or release')
    entries = {}
    for item in value['packages']:
        if type(item) is not dict or set(item) != {'name', 'version', 'sha256', 'bytes', 'boards'}:
            raise BundleError('invalid catalogue entry')
        if (not PACKAGE_NAME.fullmatch(str(item['name'])) or not SHA256.fullmatch(str(item['sha256']))
                or type(item['bytes']) is not int or not 0 < item['bytes'] <= 16 * 1024 * 1024
                or type(item['boards']) is not list or any(b not in KNOWN_BOARDS for b in item['boards'])):
            raise BundleError('invalid catalogue entry')
        entries[item['sha256']] = item
    return entries


def match_packages(bundle, catalogue_entries, board):
    """Every requested package must be a signed catalogue entry for this board."""
    chosen = []
    for item in bundle.get('packages', []):
        entry = catalogue_entries.get(item['sha256'])
        if entry is None or entry['name'] != item['name'] or entry['version'] != item['version']:
            raise BundleError('package not in the signed catalogue: ' + item['name'])
        if board not in entry['boards']:
            raise BundleError(item['name'] + ' is not catalogued for ' + board)
        chosen.append(entry)
    return chosen

#!/usr/bin/env python3
"""First-boot consumer of the WC-CONF.TXT card bundle (image builder tier (b)).

Runs once, as wc-first-config.service, on a unit that has never been claimed:
after wc-board-setup (which names the board) and before wc-identity-setup,
wc-settings, wc-management-wifi, ssh and avahi, so everything it sets is in force
for the first login.

Order of work, all-or-nothing:

1. Pristine gate. Only a unit that has never been claimed reads the bundle: the
   initramfs's factory marker exists and wc_identity's setup record does not. A
   claimed unit ignores the card entirely, so pulling the card later cannot add an
   SSH key. The unit file repeats the gate as conditions. Only the disk the sensor
   runs from is read, never a USB stick that is also named CONFIGFS.
2. Validate everything before writing anything: the shared schema
   (wc_config_bundle.validate), this unit's release and board, the timezone file.
   Packages are refused in this release (no signed catalogue is published yet);
   the verification code is kept for when one is.
3. Write only to /data: settings/hostname, settings/timezone,
   settings/regdomain.conf and the owner's authorized_keys. The root slot is never
   modified, so the signed root digest and A/B are unaffected. The hostname is
   also put into effect for this boot the way wc-board-setup does at every boot
   (/etc/hostname and /etc/hosts are regenerated from /data each boot). A
   regulatory country is applied by wc-settings, which never runs `iw reg set`
   when a self-managed Intel card is present.
4. Record the result in /data/identity/wc-first-config.json, then overwrite the
   bundle files with zeros, delete them, and leave WC-CONF.RES with the outcome and
   no secrets. A refusal writes nothing to /data and explains itself there too, and in
   wc_identity.CONFIG_REFUSED, from where it reaches WC-SETUP.TXT and the login prompts:
   those the owner opens anyway, for the setup code.

The other card files are left to their existing consumers, which run after this
one: WC-SEED.TXT (wc_identity) and wc-wifi.txt (wc_management, Cubie A7Z only).
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, '/usr/local/lib/wc-unified')
import wc_config_bundle as bundle  # noqa: E402

CARD_MOUNT = Path('/run/wc-first-config/card')
# There is no signed package catalogue yet. The checks below are ready for one.
PACKAGES_ENABLED = False

DEB_LIMIT = 16 * 1024 * 1024
TAR_LIMIT = 15 * 1024 * 1024 + 512 * 1024


class Refused(ValueError):
    pass


def unit_state(root, trusted_keys=None):
    root = Path(root)
    release = None
    release_file = root / 'etc/wlan-commander-release'
    if release_file.is_file():
        for line in release_file.read_text().splitlines():
            if line.startswith('WC_VERSION='):
                release = line.split('=', 1)[1]
    board_file = root / 'run/wc-board/board'
    keys = Path(trusted_keys) if trusted_keys else root / 'usr/share/wlan-commander/trusted-keys'
    return dict(
        release=release,
        board=board_file.read_text().strip() if board_file.is_file() else None,
        pristine=(root / 'data/identity/wc-factory-login').exists() and not (root / 'data/identity/wc-setup.json').exists(),
        already_applied=(root / 'data/identity/wc-first-config.json').exists(),
        trusted_keys=sorted(str(p) for p in keys.glob('*.pub')) if keys.is_dir() else [],
        zoneinfo=root / 'usr/share/zoneinfo',
        boot_dir=root / 'boot/firmware')


def _verify_signature(data, signature, keys):
    """Raw detached SHA-256 signature, the same scheme as verify-artifact.sh."""
    with tempfile.TemporaryDirectory(prefix='wc-first-config-') as directory:
        sig = Path(directory) / 'sig'
        sig.write_bytes(signature)
        for key in keys:
            result = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', key, '-signature', str(sig)],
                                    input=data, capture_output=True, timeout=30)
            if result.returncode == 0:
                return key
    raise Refused('package catalogue signature does not verify against any pinned release key')


def _packages(tar_bytes, conf, state):
    if len(tar_bytes) > TAR_LIMIT:
        raise Refused('WC-PKGS.TAR is larger than CONFIGFS can hold')
    members = {}
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode='r:') as tar:
        for member in tar.getmembers():
            if not member.isreg() or '/' in member.name or member.name in members or member.size > DEB_LIMIT:
                raise Refused('WC-PKGS.TAR may hold only flat regular files')
            members[member.name] = tar.extractfile(member).read()
    if not {'catalogue.json', 'catalogue.sig'} <= set(members):
        raise Refused('WC-PKGS.TAR has no signed catalogue')
    key = _verify_signature(members['catalogue.json'], members['catalogue.sig'], state['trusted_keys'])
    entries = bundle.validate_catalogue(json.loads(members['catalogue.json']), state['release'])
    chosen = bundle.match_packages(conf, entries, state['board'])
    debs = []
    for entry in chosen:
        data = members.get(entry['sha256'] + '.deb')
        if data is None or hashlib.sha256(data).hexdigest() != entry['sha256'] or len(data) != entry['bytes']:
            raise Refused('package bytes differ from the signed catalogue: ' + entry['name'])
        debs.append((entry, data))
    extra = set(members) - {'catalogue.json', 'catalogue.sig'} - {e['sha256'] + '.deb' for e, _ in debs}
    if extra:
        raise Refused('WC-PKGS.TAR holds files the bundle does not ask for')
    return key, debs


def plan(card, state):
    """Pure decision: {'status': ..., 'actions': [...]} from card files and unit state."""
    if bundle.CONF_NAME not in card:
        return dict(status='NO_BUNDLE', actions=[])
    if not state['pristine'] or state['already_applied']:
        return dict(status='IGNORED_NOT_PRISTINE', actions=[],
                    reason='this sensor has been set up already; a card bundle is only read before the first claim')
    try:
        try:
            conf = bundle.load(card[bundle.CONF_NAME])
        except bundle.BundleError as error:
            raise Refused(f'the file is damaged or was changed by hand ({error})') from error
        if conf['release'] != state['release']:
            raise Refused(f"they are for version {conf['release']}, and this sensor runs {state['release']}")
        if state['board'] not in conf['boards']:
            raise Refused(f"they are for {' or '.join(conf['boards'])}, and this sensor is {state['board']}")
        actions = []
        if 'hostname' in conf:
            actions.append(dict(kind='setting', path='data/settings/hostname', content=conf['hostname'] + '\n',
                                then='write /etc/hostname and run hostname, as wc-board-setup does'))
        if 'timezone' in conf:
            if not (state['zoneinfo'] / conf['timezone']).is_file():
                raise Refused('unknown timezone ' + conf['timezone'])
            actions.append(dict(kind='setting', path='data/settings/timezone', content=conf['timezone'] + '\n',
                                then='wc-settings.service applies it'))
        if 'regulatory_country' in conf:
            actions.append(dict(kind='setting', path='data/settings/regdomain.conf',
                                content=f"options cfg80211 ieee80211_regdom={conf['regulatory_country']}\n",
                                then='wc-settings.service applies it'))
        if conf.get('disable_onboard_bluetooth') is True:
            actions.append(dict(kind='setting', path='data/settings/bluetooth-disabled', content='1\n',
                                then='wc-bluetooth* services remain disabled'))
            boot_dir = state.get('boot_dir')
            # Only a Pi's firmware reads config-user.txt; a Dragon's boot partition is read-only.
            if boot_dir is not None and (Path(boot_dir) / 'config.txt').is_file() and state['board'] != 'radxa-dragon-q8b':
                actions.append(dict(kind='boot_config_user', path='boot/firmware/config-user.txt',
                                    line='dtoverlay=disable-bt',
                                    then='disable onboard Bluetooth UART node in /boot/firmware/config-user.txt'))
        if conf.get('ssh_authorized_keys'):
            actions.append(dict(kind='authorized_keys', path='data/home/wlanpi/.ssh/authorized_keys',
                                keys=conf['ssh_authorized_keys']))
        if (conf.get('packages') or bundle.PKGS_NAME in card) and not PACKAGES_ENABLED:
            raise Refused('packages cannot be installed from the card in this release; remove them from the bundle')
        if conf.get('packages'):
            if bundle.PKGS_NAME not in card:
                raise Refused('bundle lists packages but the card has no WC-PKGS.TAR')
            key, debs = _packages(card[bundle.PKGS_NAME], conf, state)
            actions.append(dict(kind='package_queue', path='data/package-cache/first-boot', trusted_key=key,
                                packages=[dict(name=e['name'], version=e['version'], sha256=e['sha256']) for e, _ in debs],
                                debs=[d for _, d in debs],
                                then='wc-first-packages.service installs them through the safe '
                                     'non-interactive path (install-deb.sh rules) and records them as user packages'))
        elif bundle.PKGS_NAME in card:
            raise Refused('WC-PKGS.TAR present but the bundle lists no packages')
        return dict(status='APPLY', actions=actions, bundle_sha256=conf['integrity']['sha256'])
    except (Refused, bundle.BundleError, tarfile.TarError, json.JSONDecodeError) as error:
        return dict(status='REFUSED', actions=[], reason=str(error))


def _atomic(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # The bundle leaves the card next: the rename has to survive a power cut before that.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _zero_and_unlink(path):
    """FAT unlink only frees clusters; overwrite the bytes first."""
    size = path.stat().st_size
    with open(path, 'r+b') as stream:
        stream.write(bytes(size))
        stream.flush()
        os.fsync(stream.fileno())
    path.unlink()


def apply_hostname(name, run=subprocess.run, etc=Path('/etc')):
    """What wc-board-setup does at every boot, so the name is used from this boot."""
    (etc / 'hostname').write_text(name + '\n')
    run(['hostname', name], check=True, timeout=10)
    hosts = etc / 'hosts'
    lines = [line for line in hosts.read_text().splitlines() if not line.startswith('127.0.1.1')]
    hosts.write_text('\n'.join(lines) + '\n127.0.1.1\t' + name + '\n')


def apply(decision, root, card_dir, *, live=False, owner=None):
    """Write the decision under root/data; live=True also applies the hostname now."""
    root = Path(root).resolve()
    applied = []
    for action in decision['actions']:
        # normpath: '..' must not walk a lexically /data path back out of it.
        target = Path(os.path.normpath(root / action['path']))
        if action['kind'] == 'boot_config_user':
            if target != root / 'boot/firmware/config-user.txt':
                raise Refused('refusing to write outside /boot/firmware/config-user.txt: ' + action['path'])
            existing_lines = target.read_text().splitlines() if target.is_file() and not target.is_symlink() else []
            line = action['line']
            if line not in [item.strip() for item in existing_lines]:
                updated = ('\n'.join(existing_lines + [line]) + '\n') if existing_lines else (line + '\n')
                _atomic(target, updated.encode(), 0o644)
                manifest = target.parent / 'wc-manifest.json'
                if manifest.is_file() and not manifest.is_symlink():
                    try:
                        import contract
                    except ImportError:
                        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                        import contract
                    metadata = json.loads(manifest.read_text())
                    metadata['boot_tree_sha256'] = contract.tree_hash(target.parent)
                    _atomic(manifest, (json.dumps(metadata, indent=2) + '\n').encode(), 0o644)
            applied.append(action['kind'] + ':' + action['path'])
            continue
        if not target.is_relative_to(root / 'data'):
            raise Refused('refusing to write outside /data: ' + action['path'])
        if action['kind'] == 'setting':
            _atomic(target, action['content'].encode(), 0o644)
            if live and action['path'] == 'data/settings/hostname':
                apply_hostname(action['content'].strip())
        elif action['kind'] == 'authorized_keys':
            existing = target.read_text().splitlines() if target.exists() else []
            lines = existing + [k for k in action['keys'] if k not in existing]
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _atomic(target, ('\n'.join(lines) + '\n').encode(), 0o600)
            if owner is not None:
                for path in (target.parent, target):
                    os.chown(path, *owner)
        elif action['kind'] == 'package_queue':
            for entry, data in zip(action['packages'], action['debs']):
                _atomic(target / (entry['sha256'] + '.deb'), data, 0o644)
            _atomic(target / 'queue.json', bundle.canonical(action['packages']), 0o644)
        applied.append(action['kind'] + ':' + action['path'])
    if decision['status'] == 'APPLY':
        _atomic(root / 'data/identity/wc-first-config.json',
                bundle.canonical(dict(bundle_sha256=decision['bundle_sha256'], applied=applied)), 0o600)
    card_dir = Path(card_dir)
    if decision['status'] in ('APPLY', 'REFUSED'):
        result = {k: decision[k] for k in ('status', 'reason') if k in decision}
        result['applied'] = applied
        # Consumed exactly once, applied or refused; the result file says which.
        for name in (bundle.CONF_NAME, bundle.PKGS_NAME):
            path = card_dir / name
            if path.is_file() and not path.is_symlink():
                _zero_and_unlink(path)
        _atomic(card_dir / bundle.RESULT_NAME, (json.dumps(result, indent=2) + '\n').encode(), 0o644)
    return applied


def read_card_dir(card_dir):
    card = {}
    for name in (bundle.CONF_NAME, bundle.PKGS_NAME):
        path = Path(card_dir) / name
        if path.is_file() and not path.is_symlink():
            card[name] = path.read_bytes()
    return card


def sensor(run=subprocess.run):
    """Mount CONFIGFS, plan, apply. Exit 2 on a refusal, which must not hold the boot."""
    import pwd
    import wc_identity
    device = wc_identity.own_card()
    if device is None:
        raise OSError('CONFIGFS of the disk this sensor runs from was not found')
    CARD_MOUNT.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(['mount', '-t', 'vfat', '-o', 'rw,nosuid,nodev,noexec', device, str(CARD_MOUNT)], check=True, timeout=20)
    try:
        decision = plan(read_card_dir(CARD_MOUNT), unit_state('/'))
        if decision['status'] == 'NO_BUNDLE':
            return decision
        user = pwd.getpwnam('wlanpi')
        if decision['status'] == 'REFUSED':
            _atomic(wc_identity.CONFIG_REFUSED, (decision['reason'] + '\n').encode(), 0o600)
        apply(decision, '/', CARD_MOUNT, live=True, owner=(user.pw_uid, user.pw_gid))
        os.sync()
        return decision
    finally:
        run(['umount', str(CARD_MOUNT)], check=True, timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--card-dir', help='plan against a copy of CONFIGFS instead of the card (no writes)')
    parser.add_argument('--root', default='/', help='with --card-dir: the root whose state is read')
    args = parser.parse_args()
    if args.card_dir:
        decision = plan(read_card_dir(args.card_dir), unit_state(args.root))
    else:
        if os.geteuid() != 0:
            raise SystemExit('wc-first-config requires root')
        decision = sensor()
    shown = dict(decision, actions=[{k: v for k, v in a.items() if k != 'debs'} for a in decision['actions']])
    print(json.dumps(shown, indent=2))
    if decision['status'] == 'REFUSED':
        raise SystemExit(2)


if __name__ == '__main__':
    main()

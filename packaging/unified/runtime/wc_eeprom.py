#!/usr/bin/python3
"""Explicit, journalled Pi 4 SD recovery updates. No direct EEPROM writes."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wc_ab as ab
import wc_eeprom_guard as guard
from wc_eeprom_probe import inspect, MIN_AB_TIMESTAMP

STATE = guard.STATE
BUNDLE = Path('/usr/share/wc-eeprom/maintenance.tar')
MEMBERS = {'manifest.json', 'pieeprom.bin', 'recovery.bin', 'rpi-eeprom-config', 'rpi-eeprom-digest', 'LICENSE'}
BOOT_FILES = ('pieeprom.upd', 'pieeprom.sig', 'recovery.bin')
RECOVERY_FILES = BOOT_FILES + ('RECOVERY.000', 'recovery.000', 'pieeprom.bin', 'vl805.bin', 'vl805.sig')
TERMINAL = guard.TERMINAL


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def command(*args):
    return subprocess.run([str(x) for x in args], capture_output=True, text=True, check=True, timeout=120).stdout


def identifier(value):
    if str(uuid.UUID(value)) != value:
        raise ValueError('Invalid EEPROM operation identifier')
    return value


def job_dir(job):
    return STATE / 'operations' / identifier(job['id'])


def save(job, state=None, reason=None):
    if state is not None:
        job['state'] = state
    if reason is not None:
        job['reason'] = reason
    job['updated_monotonic'] = time.monotonic()
    ab.atomic(job_dir(job) / 'operation.json', json.dumps(job, sort_keys=True))
    ab.atomic(STATE / 'active.json', json.dumps(job, sort_keys=True))
    return job


def active():
    pointer = STATE / 'active.json'
    if not pointer.exists():
        return None
    job = json.loads(pointer.read_text())
    identifier(job['id'])
    if not isinstance(job.get('state'), str):
        raise ValueError('Invalid EEPROM operation journal; inspect before continuing')
    return job


def manifest(archive=BUNDLE, destination=None):
    if archive.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('EEPROM maintenance bundle exceeds size limit')
    with tarfile.open(archive, 'r:') as bundle:
        entries = bundle.getmembers()
        if len(entries) != len(MEMBERS) or {m.name for m in entries} != MEMBERS:
            raise ValueError('Unexpected maintenance bundle contents')
        contents = {}
        for entry in entries:
            if not entry.isfile() or entry.size > 2 * 1024 * 1024:
                raise ValueError('Unsafe maintenance bundle entry')
            contents[entry.name] = bundle.extractfile(entry).read()
    policy = json.loads(contents['manifest.json'])
    if (policy.get('schema') != 1 or policy.get('soc') != '2711' or
            policy.get('target_timestamp') != 1779045198 or
            policy.get('upstream_commit') != '1b49f4c51a6dc2ed9e054b1d49d0b80193156dbc'):
        raise ValueError('Unsupported EEPROM maintenance policy')
    if set(policy['sha256']) != MEMBERS - {'manifest.json'}:
        raise ValueError('Incomplete maintenance checksums')
    for name, value in contents.items():
        if name != 'manifest.json' and hashlib.sha256(value).hexdigest() != policy['sha256'][name]:
            raise ValueError('EEPROM maintenance content hash mismatch')
        if destination:
            (destination / name).write_bytes(value)
    return policy


def eligibility(info, policy):
    if not info['commander']:
        return 'Stock images support inspection only; use the official Raspberry Pi update instructions'
    if 'raspberrypi,4-model-b' not in info['compatible']:
        return 'Guided writes are not qualified for this board'
    if info['compatibility'] == 'compatible':
        return 'Compatible EEPROM; no update is needed'
    if info['compatibility'] != 'update_required' or info['timestamp'] is None:
        return 'EEPROM compatibility is unknown; update refused'
    if info['timestamp'] >= policy['target_timestamp']:
        return 'EEPROM downgrades and reinstalls are prohibited'
    profiles = policy.get('qualified_profiles', [])
    matched = [p for p in profiles if p['revision'] == info['revision'] and
               p['source_min'] <= info['timestamp'] <= p['source_max'] and
               re.fullmatch('[0-9a-f]{64}', p.get('evidence_sha256', ''))]
    if not matched:
        return 'This board/firmware combination has not passed EEPROM update qualification'
    if info['boot_mode'] != 1:
        return 'Only verified SD-card boot is supported'
    if info['signed'] or (info['signed'] is None and
                         (info['capabilities'] is None or info['capabilities'] & 128)):
        return 'Secure boot state is enabled or unknown; update refused'
    minimum = info['minimum_manufacture_version']
    if minimum is not None and minimum > policy['manufacture_version']:
        return 'Target firmware predates the board manufacture requirement'
    if not info['serial'] or not info['boot_id']:
        return 'Device identity is unavailable'
    return None


def status():
    info = inspect()
    info['maintenance_installed'] = True
    try:
        policy = manifest()
        info['target'] = policy['target_timestamp']
        info['update_reason'] = eligibility(info, policy)
        info['update_available'] = info['update_reason'] is None
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
        info['update_reason'] = 'Verified EEPROM maintenance package is unavailable'
    try:
        job = active()
        info['operation'] = public_job(job) if job else None
        if (job and job['state'] in ('preparing', 'activation_queued', 'activating') and
                info['boot_id'] == job['boot_id'] and time.monotonic() - job.get('updated_monotonic', 0) > 5):
            unit = ('wc-eeprom-' if job['state'] == 'preparing' else 'wc-eeprom-activate-') + job['id']
            try:
                observed = subprocess.run(['systemctl', 'show', unit, '--property=ActiveState', '--value'],
                                          capture_output=True, text=True, timeout=3)
                running = observed.returncode == 0 and observed.stdout.strip() in ('active', 'activating', 'reloading')
            except (OSError, subprocess.SubprocessError):
                running = False
            if not running:
                info['operation'].update(state='needs_attention', reason='Maintenance worker stopped without a result. Inspect or cancel; no automatic retry.')
        if job and job['state'] not in TERMINAL:
            info['update_available'] = False
            info['update_reason'] = 'Finish the existing EEPROM operation first'
    except (OSError, ValueError, KeyError, TypeError):
        info.update(update_available=False, update_reason='EEPROM journal is unreadable; inspect before continuing')
    return info


def public_job(job):
    return {k: job.get(k) for k in ('id', 'state', 'reason', 'serial', 'target', 'backup_path', 'backup_sha256', 'ssh_host_key')}


def read_config():
    alias = Path('/sys/firmware/devicetree/base/aliases/blconfig').read_bytes().rstrip(b'\0').decode()
    target = (Path('/sys/firmware/devicetree/base') / alias.lstrip('/')).resolve()
    for device in Path('/sys/bus/nvmem/devices').iterdir():
        if (device / 'of_node').resolve() == target:
            with (device / 'nvmem').open('rb') as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                break
            config = raw.rstrip(b'\0').decode('utf-8')
            if not config.strip() or '=' not in config:
                break
            for line in config.splitlines():
                key, _, value = line.partition('=')
                if key.strip() in ('FREEZE_VERSION', 'SIGNED_BOOT', 'DISABLE_AUTO_UPDATE') and value.strip().split('#')[0].strip() != '0':
                    raise ValueError('EEPROM configuration prohibits guided updates')
            return config
    raise ValueError('Cannot read and preserve the current EEPROM configuration')


def power_sample():
    alarms = []
    for sensor in Path('/sys/class/hwmon').glob('hwmon*'):
        if (sensor / 'name').read_text().strip() == 'rpi_volt':
            alarms.append((sensor / 'in0_lcrit_alarm').read_text().strip())
    if alarms != ['0']:
        raise ValueError('Undervoltage is present or power-health evidence is unavailable')
    temperatures = [int((p / 'temp').read_text()) for p in Path('/sys/class/thermal').glob('thermal_zone*')
                    if (p / 'type').read_text().strip() in ('cpu-thermal', 'cpu_thermal')]
    if not temperatures or any(t < 0 or t >= 70000 for t in temperatures):
        raise ValueError('CPU temperature is unavailable or at least 70 C')


def power_window():
    journal = subprocess.run(['journalctl', '-k', '-b', '--no-pager', '-o', 'cat',
                              '--grep=Failed to get throttled'],
                             capture_output=True, text=True, timeout=120)
    # journalctl returns 1 with empty output when a grep has no matches.
    if journal.returncode not in (0, 1) or journal.stderr.strip():
        raise ValueError('Power-health journal is unavailable')
    if journal.stdout.strip() not in ('', '-- No entries --'):
        raise ValueError('Firmware voltage monitoring reported an error')
    for n in range(16):
        power_sample()
        if n < 15:
            time.sleep(2)


def updater():
    return runpy.run_path('/usr/local/sbin/wc-update', run_name='wc_eeprom_health')


def health(baseline=None):
    api = updater()
    env = api['Env']()
    baseline = baseline or dict(radios=api['radio_fingerprint'](env), board_identified=api['board_identified'](env))
    checks = api['health_checks'](env, baseline)
    for unit in ('wlanpi-core', 'wc-thermal', 'wc-board-setup', 'wc-monitor-boot'):
        command('systemctl', 'is-active', '--quiet', unit)
    if any(not ok for _, ok, _ in checks):
        raise ValueError('Device health check failed: ' + repr(checks))
    power_sample()
    return baseline


def card_id(disk):
    if not re.fullmatch(r'/dev/mmcblk[0-9]+', disk):
        raise ValueError('Unrecognized EEPROM recovery disk')
    cid = (Path('/sys/class/block') / Path(disk).name / 'device/cid').read_text().strip().lower()
    if not re.fullmatch('[0-9a-f]{32}', cid):
        raise ValueError('SD card identity is unavailable')
    return cid


def boot_layout():
    state = ab.device_state()
    state['card_cid'] = card_id(state['disk'])
    if state['board'] != 'raspberry-pi-4':
        raise ValueError('Only qualified Pi 4 boards may activate EEPROM maintenance')
    props = Path('/proc/device-tree/chosen/bootloader')
    if (props / 'tryboot').read_bytes() != bytes(4):
        raise ValueError('A trial is active or trial state is unavailable')
    if int.from_bytes((props / 'partition').read_bytes(), 'big') != state['active_boot_partition']:
        raise ValueError('Firmware boot partition disagrees with the mounted boot slot')
    import configparser
    with ab.mounted(state['disk'] + 'p1', 'vfat') as selector:
        text = (selector / 'autoboot.txt').read_text()
        cfg = configparser.ConfigParser(); cfg.read_string(text)
        default = cfg.get('all', 'boot_partition')
        if cfg.get('all', 'tryboot_a_b') != '1' or default not in ('2', '3'):
            raise ValueError('Unsupported boot selector')
        state['selector'] = text
        state['default_set'] = 'A' if default == '2' else 'B'
    # Both possible destinations must carry this exact verifier and pending-update guard.
    if not ab.inactive_root_ready(state):
        raise ValueError('The alternate slot is still being prepared after first boot; try again in a few minutes')
    with ab.mounted(state['inactive_root'], 'ext4') as root:
        for name in ('wc_eeprom.py', 'wc_eeprom_guard.py', 'wc_eeprom_probe.py', 'wc_ab.py'):
            source = Path(__file__).parent / name
            if digest(root / 'usr/local/lib/wc-unified' / name) != digest(source):
                raise ValueError('Both OS slots need the same EEPROM maintenance runtime before activation')
        if 'WC_LAYOUT=unified-ab-v2' not in (root / 'etc/wlan-commander-release').read_text().splitlines():
            raise ValueError('The alternate slot is not a supported Commander installation')
    for slot, source in [('active', Path('/boot/firmware')), ('inactive', None)]:
        if source:
            meta = ab.contract.load_manifest(source / 'wc-manifest.json', board=state['board'])
            if ab.contract.tree_hash(source) != meta['boot_tree_sha256']:
                raise ValueError('Boot file integrity check failed')
        else:
            with ab.mounted(state['inactive_boot'], 'vfat') as boot:
                meta = ab.contract.load_manifest(boot / 'wc-manifest.json', board=state['board'])
                if ab.contract.tree_hash(boot) != meta['boot_tree_sha256']:
                    raise ValueError('Alternate boot file integrity check failed')
    for marker in (Path('/data/wlan-commander/update/pending.json'), Path('/data/wlan-commander/update/staged.json')):
        if marker.exists():
            raise ValueError('Finish or clear the pending OS update before EEPROM maintenance')
    return state


@contextmanager
def locked():
    with open('/run/lock/wc-ab.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def checked_job(operation, serial):
    job = active()
    if not job or job['id'] != identifier(operation) or job['serial'] != serial:
        raise ValueError('EEPROM operation does not match this request')
    if inspect()['serial'] != serial:
        raise ValueError('Connected device identity changed')
    return job


def start(operation, serial, host_key):
    info = inspect()
    policy = manifest()
    reason = eligibility(info, policy)
    if reason or serial != info['serial']:
        raise ValueError(reason or 'Device identity changed')
    if not host_key or not re.fullmatch(r'[A-Za-z0-9+/]{43}', host_key):
        raise ValueError('Negotiated SSH host key is required')
    guard.require_clear()
    owner = int(os.environ.get('SUDO_UID', '0'))
    if owner <= 0:
        raise ValueError('Start from the authenticated app SSH account, not a root shell')
    directory = STATE / 'operations' / identifier(operation)
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    STATE.chmod(0o700)
    job = dict(id=operation, serial=serial, owner=owner, target=policy['target_timestamp'], ssh_host_key=host_key,
               boot_id=info['boot_id'], original=info, state='preparing', reason='Checking hardware and preparing recovery backup')
    save(job)
    command('systemd-run', '--quiet', '--no-block', '--unit=wc-eeprom-' + operation,
            '/usr/local/sbin/wc-eeprom', 'prepare', '--operation', operation, '--serial', serial)
    return public_job(job)


def prepare(job):
    ab.reserve_maintenance()
    directory = job_dir(job)
    private = directory / 'bundle'; private.mkdir()
    for suffix in ('', '.sig'):
        origin = Path(str(BUNDLE) + suffix)
        if origin.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('Oversized maintenance artifact')
        shutil.copyfile(origin, directory / ('maintenance.tar' + suffix))
    command(ab.VERIFIER, directory / 'maintenance.tar', directory / 'maintenance.tar.sig')
    policy = manifest(directory / 'maintenance.tar', private)
    info = inspect()
    reason = eligibility(info, policy)
    if reason or info['boot_id'] != job['boot_id'] or info['serial'] != job['serial']:
        raise ValueError(reason or 'Device changed since preparation was requested')
    state = boot_layout()
    if shutil.disk_usage(STATE).free < 512 * 1024 * 1024:
        raise ValueError('At least 512 MiB of free persistent storage is required')
    power_window()
    job['baseline'] = health()
    config = read_config()
    (directory / 'boot.conf').write_text(config)
    (directory / 'before.json').write_text(json.dumps(info, indent=2))
    command('/usr/bin/python3', private / 'rpi-eeprom-config', '--config', directory / 'boot.conf',
            '--out', directory / 'pieeprom.upd', private / 'pieeprom.bin')
    extracted = command('/usr/bin/python3', private / 'rpi-eeprom-config', directory / 'pieeprom.upd')
    if extracted.strip() != config.strip():
        raise ValueError('Prepared firmware changed the EEPROM configuration')
    command('/bin/sh', private / 'rpi-eeprom-digest', '-c', '2711', '-i', directory / 'pieeprom.upd',
            '-o', directory / 'pieeprom.sig')
    shutil.copyfile(private / 'recovery.bin', directory / 'recovery.bin')
    with ab.mounted(state['disk'] + 'p1', 'vfat') as selector:
        if any((selector / f).exists() for f in RECOVERY_FILES):
            raise ValueError('Existing EEPROM maintenance files require manual inspection')
    command('dd', 'if=' + state['disk'] + 'p1', 'of=' + str(directory / 'selector.img'), 'bs=1M', 'status=none')
    command('tar', '-C', '/boot/firmware', '-czf', directory / 'boot-active.tar.gz', '.')
    with ab.mounted(state['inactive_boot'], 'vfat') as boot:
        command('tar', '-C', boot, '-czf', directory / 'boot-alternate.tar.gz', '.')
    job.update(layout=state, config_sha256=hashlib.sha256(config.encode()).hexdigest(),
               bundle_sha256=digest(directory / 'maintenance.tar'),
               boot_files={name: digest(directory / name) for name in BOOT_FILES})
    (directory / 'recovery-instructions.txt').write_text(
        'Pi 4 recovery: retain this backup and the original SD card. Use a separate SD card.\n'
        'The maintenance bundle contains pinned official recovery.bin and firmware. boot.conf is your saved configuration.\n'
        'Restore using Raspberry Pi Imager bootloader recovery, then restore this configuration with the official tools.\n'
        'Recovery may reset settings until boot.conf is restored. Do not downgrade firmware.\n'
        'https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#bootloader_reflash\n'
        'No raw EEPROM dump is included. Never remove power during firmware programming.\n')
    backup = directory / 'recovery.tar.gz'
    names = ['boot.conf', 'before.json', 'selector.img', 'boot-active.tar.gz', 'boot-alternate.tar.gz',
             'maintenance.tar', 'maintenance.tar.sig', 'recovery-instructions.txt']
    checksums = {name: digest(directory / name) for name in names}
    (directory / 'checksums.json').write_text(json.dumps(checksums, indent=2))
    with tarfile.open(backup, 'w:gz') as archive:
        for name in names + ['checksums.json']:
            archive.add(directory / name, arcname=name, recursive=False)
    # Export a read-only copy to the requesting SSH user for SFTP; private inputs stay root-owned.
    export_parent = Path('/data/updates')
    export_parent.mkdir(mode=0o755, exist_ok=True)
    if export_parent.is_symlink():
        raise ValueError('Unsafe backup export directory')
    export = export_parent / ('eeprom-' + job['id'] + '-recovery.tar.gz')
    with export.open('xb') as out, backup.open('rb') as src:
        shutil.copyfileobj(src, out); out.flush(); os.fsync(out.fileno())
    export.chmod(0o400); os.chown(export, job['owner'], -1)
    job.update(backup_path=str(export), backup_sha256=digest(backup))
    save(job, 'prepared', 'Recovery backup ready; download and verify it before activating')


def same_boot(job):
    if inspect()['boot_id'] != job['boot_id']:
        raise ValueError('Boot changed; reconcile this operation before changing its files')


def arm(job, backup_sha256):
    if job['state'] not in ('prepared', 'activation_queued') or backup_sha256 != job['backup_sha256']:
        raise ValueError('A verified off-device recovery backup is required')
    same_boot(job)
    ab.reserve_maintenance()
    directory = job_dir(job)
    policy = manifest(directory / 'maintenance.tar')
    command(ab.VERIFIER, directory / 'maintenance.tar', directory / 'maintenance.tar.sig')
    reason = eligibility(inspect(), policy)
    if reason:
        raise ValueError(reason)
    state = boot_layout()
    if state != job['layout'] or digest(directory / 'maintenance.tar') != job['bundle_sha256']:
        raise ValueError('Boot layout or maintenance artifact changed')
    if hashlib.sha256(read_config().encode()).hexdigest() != job['config_sha256']:
        raise ValueError('EEPROM configuration changed after preparation')
    power_window(); health(job['baseline'])
    if any(digest(directory / name) != job['boot_files'][name] for name in BOOT_FILES):
        raise ValueError('Prepared update files changed')
    with ab.mounted(state['disk'] + 'p1', 'vfat', writable=True) as selector:
        if any((selector / f).exists() for f in RECOVERY_FILES):
            raise ValueError('Unexpected existing EEPROM recovery file')
        job['activation_started'] = True
        save(job, 'activating', 'Installing verified recovery files; do not power off')
        # Activation last. Each file is flushed before its final name becomes visible.
        for name in BOOT_FILES:
            temporary = selector / ('.wc-eeprom-' + name)
            with temporary.open('xb') as out, (directory / name).open('rb') as src:
                shutil.copyfileobj(src, out); out.flush(); os.fsync(out.fileno())
            os.rename(temporary, selector / name)
            os.sync()
            if digest(selector / name) != job['boot_files'][name]:
                raise ValueError('EEPROM activation readback failed')
    with ab.mounted(state['disk'] + 'p1', 'vfat') as selector:
        if any(digest(selector / n) != job['boot_files'][n] for n in BOOT_FILES):
            raise ValueError('Remounted EEPROM files failed verification')
    save(job, 'armed', 'Ready for clean shutdown and physical power cycle; keep power connected during the next boot')


def remove_owned_files(job, selector):
    for name in ('recovery.bin', 'RECOVERY.000', 'recovery.000', 'pieeprom.sig', 'pieeprom.upd'):
        path = selector / name
        if path.exists():
            expected = job['boot_files']['recovery.bin' if name.lower() == 'recovery.000' else name]
            if digest(path) != expected:
                raise ValueError('Recovery file ownership cannot be verified; leaving files untouched')
    for name in ('recovery.bin', 'RECOVERY.000', 'recovery.000', 'pieeprom.sig', 'pieeprom.upd'):
        (selector / name).unlink(missing_ok=True)
    os.sync()


def cancel(job):
    if job['state'] in TERMINAL:
        return
    if job.get('activation_started'):
        same_boot(job)
        if card_id(job['layout']['disk']) != job['layout']['card_cid']:
            raise ValueError('Recovery SD card changed; cancellation refused')
    ab.reserve_maintenance()
    if job.get('activation_started'):
        with ab.mounted(job['layout']['disk'] + 'p1', 'vfat', writable=True) as selector:
            remove_owned_files(job, selector)
            for name in BOOT_FILES:
                path = selector / ('.wc-eeprom-' + name)
                # Interrupted temporary copies are harmless and must not be mistaken for activation.
                if path.exists():
                    path.unlink()
    save(job, 'cancelled', 'EEPROM activation cancelled; installed firmware was not changed by cancellation')


def reconcile(job):
    if job['state'] in TERMINAL or inspect()['boot_id'] == job['boot_id']:
        return
    info = inspect()
    policy = manifest(job_dir(job) / 'maintenance.tar')
    if info['timestamp'] != job['target'] or info['version'] != policy['target_revision']:
        save(job, 'needs_attention', 'Target EEPROM is not running; no automatic retry will be attempted')
        return
    if info['serial'] != job['serial'] or hashlib.sha256(read_config().encode()).hexdigest() != job['config_sha256']:
        raise ValueError('Post-update device identity or EEPROM configuration mismatch')
    state = ab.boot_state()
    if card_id(state['disk']) != job['layout']['card_cid']:
        raise ValueError('Post-update SD card identity changed')
    if state['is_tryboot'] or state['active_set'] != job['layout']['default_set'] or state['active_set'] != state['default_set']:
        raise ValueError('Unexpected post-update boot slot')
    health(job['baseline'])
    with ab.mounted(state['disk'] + 'p1', 'vfat', writable=True) as selector:
        if (selector / 'autoboot.txt').read_text() != job['layout']['selector']:
            raise ValueError('Boot selector changed')
        if (selector / 'recovery.bin').exists():
            raise ValueError('Recovery executable was not consumed; inspect before another reboot')
        remove_owned_files(job, selector)
    job['verified_boot_id'] = info['boot_id']
    save(job, 'verified', 'EEPROM version, configuration, boot slot and device health verified')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['status', 'start', 'prepare', 'arm', 'activate', 'cancel', 'shutdown', 'reconcile'])
    parser.add_argument('--operation'); parser.add_argument('--serial'); parser.add_argument('--backup-sha256'); parser.add_argument('--host-key')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Authenticated root access is required')
    if args.action == 'status':
        return status()
    with locked():
        if args.action == 'start':
            return start(args.operation, args.serial, args.host_key)
        job = active() if args.action == 'reconcile' else checked_job(args.operation, args.serial)
        if not job:
            return dict(state='idle')
        if args.action in ('arm', 'cancel', 'shutdown') and args.host_key != job.get('ssh_host_key'):
            raise ValueError('SSH identity does not match the original EEPROM request')
        if args.action in ('prepare', 'activate') and job['state'] in TERMINAL:
            return public_job(job)
        try:
            if args.action == 'prepare':
                if job['state'] != 'preparing':
                    raise ValueError('Operation is not preparing')
                prepare(job)
            elif args.action == 'arm':
                if job['state'] != 'prepared' or args.backup_sha256 != job['backup_sha256']:
                    raise ValueError('Download and verify the recovery backup first')
                job['backup_ack'] = args.backup_sha256
                save(job, 'activation_queued', 'Rechecking power and device configuration before activation')
                command('systemd-run', '--quiet', '--no-block', '--unit=wc-eeprom-activate-' + job['id'],
                        '/usr/local/sbin/wc-eeprom', 'activate', '--operation', job['id'], '--serial', job['serial'])
            elif args.action == 'activate':
                arm(job, job.get('backup_ack'))
            elif args.action == 'cancel':
                cancel(job)
            elif args.action == 'reconcile':
                reconcile(job)
            elif args.action == 'shutdown':
                if job['state'] != 'armed':
                    raise ValueError('EEPROM operation is not armed')
                same_boot(job); ab.reserve_maintenance(); power_sample()
                save(job, 'waiting_for_power_cycle', 'Shutting down. Power-cycle only after shutdown; keep power connected during the next boot')
                command('systemctl', 'poweroff', '--no-block')
        except Exception as error:
            save(job, 'needs_attention', str(error))
            raise
        return public_job(job)


if __name__ == '__main__':
    try:
        print(json.dumps(main(), separators=(',', ':')))
    except Exception as error:
        print(json.dumps(dict(error=str(error)), separators=(',', ':')))
        sys.exit(1)

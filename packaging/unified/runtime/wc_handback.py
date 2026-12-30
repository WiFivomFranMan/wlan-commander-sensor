"""Hand an update back to the image that staged it without the owner's changes.

stage() runs in the image being replaced. A sensor on 2.1.34 stages a newer
image with 2.1.34's updater, which carries nothing, so the trial slot boots
without the owner's packages. The previous slot is intact during that trial.
prepare(), called by `wc-update confirm` before its health checks, reads it
read-only and decides:
- nothing to carry: write the receipt and let the trial commit, with no extra
  reboot and no write to the previous slot;
- something to carry: copy this image's update machinery into the previous slot
  as new files (backed up, verified, restored on any failure), record a restage
  request on DATA and reboot once without committing. The firmware returns to
  the previous slot, whose restage unit stages the same signed artifact again
  with this updater, carrying everything before the new image's first boot;
- anything else (an undescribed base, a held update, a second attempt): fail,
  so the confirm takes its one bounded rollback.
STATUS is the owner-visible record of all of it, for the console and the apps.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wc_userlayer as layer

# Readable by the console and, over SSH, by the phone apps (wc-update's state dir).
STATUS = Path('/data/wlan-commander/update/keeping-apps.json')
REQUEST = layer.STATE/'restage.json'
# This image's update machinery, as the running new slot has it.
LIB = Path('/usr/local/lib/wc-unified')
UPDATER = Path('/usr/local/sbin/wc-update')
BASES = layer.OLDER_BASES
INDEX = Path('/boot/firmware/wc-base-index.json.gz')
MANIFEST = Path('/boot/firmware/wc-base-manifest.json.gz')
BOOT_RECEIPT = Path('/boot/firmware/wc-user-layer.json')
LIVE_STATUS = Path('/var/lib/dpkg/status')
# Where it goes in the previous slot. Excluded from every delta (wc_userlayer).
TREE = layer.HANDBACK_TREE
UNIT_NAME = 'wc-userlayer-restage.service'
UNIT = 'etc/systemd/system/' + UNIT_NAME
WANTS = 'etc/systemd/system/wc-update-confirm.service.wants/' + UNIT_NAME
ROOT_MARGIN = 64 * layer.MIB
RESTAGE_ATTEMPTS = 2         # a power cut during the restage gets one retry
PREPARE_ATTEMPTS = 3         # a power cut during the hand-back gets two
# Every automatic step: while one of these is recorded, a trial of the same
# generation without a receipt is a loop, never a fresh start.
IN_PROGRESS = ('restarting', 'restaging', 'installing', 'confirming')
MESSAGES = {
    'preparing': 'Preparing to keep your apps (restart 1 of 2)',
    'restarting': 'Restarting to keep your apps (restart 1 of 2)',
    'restaging': 'Keeping your apps: preparing the update again',
    'installing': 'Keeping your apps: installing the update (restart 2 of 2)',
    'confirming': 'Checking your apps on the new version (restart 2 of 2)',
    'waiting': 'The update is ready again with your apps; install it to finish',
    'done': 'Update installed; your apps were kept',
    'not_needed': 'Nothing to carry; the update installs directly',
}
STEPS = {'preparing': 1, 'restarting': 1, 'restaging': 2, 'installing': 2, 'confirming': 2}


class HandbackError(Exception):
    pass


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def set_status(state, generation, **fields):
    value = load(STATUS) or {}
    value = value if value.get('generation') == generation else {}
    value.update(schema=1, generation=generation, state=state, step=STEPS.get(state, 0), steps=2,
                 message=fields.pop('message', None) or MESSAGES.get(state, ''), time=time.time(),
                 rollback=state == 'failed')
    value.setdefault('error', None)
    value.update(fields)
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    layer.atomic(STATUS, json.dumps(value, indent=1, sort_keys=True) + '\n', mode=0o644)
    return value


def supported():
    """Versions whose base this image can describe, besides self-describing ones."""
    try:
        return sorted(p.name for p in Path(BASES).iterdir() if p.is_dir())
    except OSError:
        return []


def receipt_for_nothing(generation, artifact_sha256, from_version):
    status_text = LIVE_STATUS.read_bytes()
    value = dict(schema=1, metadata_protocol=layer.METADATA_PROTOCOL, generation=generation, artifact_sha256=artifact_sha256, packages={}, purged=[],
                 dropped=[], units={}, merges=[], files=0, etc=0,
                 dpkg_status_sha256=hashlib.sha256(status_text).hexdigest(),
                 source=f'trial: nothing to carry from {from_version}')
    layer.RECEIPTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    layer.atomic(layer.RECEIPTS/f'{generation}.json', json.dumps(value, indent=1, sort_keys=True) + '\n')
    return value


def carried_files(plan, old_root):
    """Added files and package data, not the directories that hold them (as the report lists them)."""
    changes = plan['changes']
    return [e for e in changes['files'] + changes['var'] if not (Path(old_root)/e['path']).is_dir()]


def empty(plan, old_root):
    """Nothing worth a restart: an empty directory alone is not the owner's software."""
    return not (plan['install'] or plan['purge'] or plan['changes']['etc'] or carried_files(plan, old_root)
                or any((plan['accounts'] or {}).values()) or (plan.get('boot') or {}).get('has_changes'))


# --------------------------------------------------------------------------
# .debs from the previous slot, offline first
# --------------------------------------------------------------------------

def repack(package, architecture, old_root):
    """dpkg-repack the installed package from the previous slot (read-only)."""
    work = Path(tempfile.mkdtemp(prefix='.repack-', dir=layer.STATE))
    try:
        layer.run('dpkg-repack', f'--root={old_root}', f'{package}:{architecture}'
                  if architecture not in ('all', '') else package, cwd=work)
        built = sorted(work.glob('*.deb'))
        if len(built) != 1:
            raise HandbackError(f'dpkg-repack produced no package for {package}')
        return built[0], work
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


def collect(sets, old_root):
    """Exact .debs for everything carried: DATA, the old slot's archives, then dpkg-repack.

    Anything still missing is left to record(), whose last resort is an
    exact-version download.
    """
    layer.DEBS.mkdir(parents=True, exist_ok=True, mode=0o700)
    wanted = {**sets['user'], **sets['deps'], **sets['upgraded'], **sets.get('kept', {})}
    sources = {}
    for package, (version, architecture) in sorted(wanted.items()):
        target = layer.DEBS/layer.deb_name(package, version, architecture)
        if target.is_file() and layer.matches_installed(target, package, version, architecture, old_root):
            sources[package] = 'cache'
            continue
        archived = Path(old_root)/'var/cache/apt/archives'/target.name
        if archived.is_file() and layer.matches_installed(archived, package, version, architecture, old_root):
            if shutil.disk_usage(layer.STATE).free - archived.stat().st_size < layer.DATA_FLOOR:
                raise HandbackError('not enough space on the data partition for your packages')
            shutil.copyfile(archived, target)
            sources[package] = 'old archives'
            continue
        if shutil.disk_usage(layer.STATE).free < layer.DATA_FLOOR:
            raise HandbackError('not enough space on the data partition for your packages')
        try:
            built, work = repack(package, architecture, old_root)
        except (HandbackError, subprocess.CalledProcessError, OSError):
            continue                                   # record() tries the download
        try:
            if layer.matches_installed(built, package, version, architecture, old_root):
                os.replace(built, target)
                sources[package] = 'dpkg-repack'
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return sources


# --------------------------------------------------------------------------
# writing to the previous slot: new files, backed up, verified, restorable
# --------------------------------------------------------------------------

def sha(path):
    return layer.base.digest(path)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def payload(generation):
    """[(relative target, kind, source or link, mode)] for the previous slot."""
    home = f'{TREE}/{generation[:16]}'
    items = []
    for source in sorted(LIB.glob('*.py')):
        items.append((f'{home}/lib/{source.name}', 'file', source, 0o755 if source.name == 'wc_ab.py' else 0o644))
    items.append((f'{home}/bin/wc-update', 'file', UPDATER, 0o755))
    for name in ('update-alternate-partition', 'tryboot-alternate', 'boot-info'):
        items.append((f'{home}/bin/{name}', 'link', '../lib/wc_ab.py', None))
    for source in sorted(p for p in Path(BASES).rglob('*') if p.is_file()):
        items.append((f'{home}/base-images/{source.relative_to(BASES)}', 'file', source, 0o644))
    unit = (f'[Unit]\nDescription=Stage the update again with your apps carried over\n'
            f'After=wc-update-confirm.service\nRequiresMountsFor=/data\n'
            f'ConditionPathExists={REQUEST}\n\n[Service]\nType=oneshot\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n'
            f'ExecStart=/usr/bin/python3 -B /{home}/lib/wc_handback.py restage\nTimeoutStartSec=infinity\n')
    items.append((UNIT, 'text', unit, 0o644))
    items.append((WANTS, 'link', '/' + UNIT, None))
    return home, items


def write_one(root, relative, kind, source, mode):
    target = Path(root)/relative
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.wc-handback')
    if os.path.lexists(temporary):
        os.unlink(temporary)
    if kind == 'link':
        os.symlink(source, temporary)
    else:
        data = Path(source).read_bytes() if kind == 'file' else source.encode()
        with open(temporary, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
    os.replace(temporary, target)
    fsync_dir(target.parent)


def matches(root, relative, kind, source):
    target = Path(root)/relative
    if kind == 'link':
        return target.is_symlink() and os.readlink(target) == source
    if target.is_symlink() or not target.is_file():
        return False
    expected = hashlib.sha256(Path(source).read_bytes() if kind == 'file' else source.encode()).hexdigest()
    return sha(target) == expected


def install(root, generation):
    """Write the hand-back into the previous slot; on any failure leave it exactly as it was."""
    root = Path(root)
    home, items = payload(generation)
    backup = root/f'{home}.backup'
    needed = sum(Path(s).stat().st_size if k == 'file' else len(s) for _, k, s, _ in items) + ROOT_MARGIN
    if shutil.disk_usage(root).free < needed:
        raise HandbackError(f'the previous system has less than {needed // layer.MIB} MiB free')
    created, replaced, made = [], [], []
    try:
        for relative, kind, source, mode in items:
            target = root/relative
            missing = target.parent
            while not missing.exists():
                made.append(missing)
                missing = missing.parent
            if os.path.lexists(target):
                saved = backup/relative
                saved.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    os.symlink(os.readlink(target), saved)
                else:
                    shutil.copy2(target, saved)
                fsync_dir(saved.parent)
                replaced.append(relative)
            else:
                created.append(relative)
            write_one(root, relative, kind, source, mode)
        wrong = [relative for relative, kind, source, _ in items if not matches(root, relative, kind, source)]
        if wrong:
            raise HandbackError('the copied update files do not match this image: ' + ', '.join(wrong[:3]))
    except BaseException as error:
        restore(root, created, replaced, made, backup)
        if isinstance(error, (HandbackError, OSError)):
            raise HandbackError(f'could not prepare the previous system to keep your apps: {error}') from error
        raise
    return dict(home='/' + home, backup='/' + str(backup.relative_to(root)), created=created, replaced=replaced)


def restore(root, created, replaced, made, backup):
    for relative in created:
        target = Path(root)/relative
        if os.path.lexists(target):
            os.unlink(target)
    for relative in replaced:
        saved, target = backup/relative, Path(root)/relative
        temporary = target.with_name('.' + target.name + '.wc-restore')
        if os.path.lexists(temporary):
            os.unlink(temporary)
        if saved.is_symlink():
            os.symlink(os.readlink(saved), temporary)
        else:
            shutil.copy2(saved, temporary)
        os.replace(temporary, target)
    for directory in sorted(made, key=lambda p: len(p.parts), reverse=True):
        shutil.rmtree(directory, ignore_errors=True)
    shutil.rmtree(backup, ignore_errors=True)
    for path in {Path(root)/r for r in created + replaced}:
        if path.parent.exists():
            fsync_dir(path.parent)
    os.sync()


# --------------------------------------------------------------------------
# the trial: decide, and hand back when there is something to carry
# --------------------------------------------------------------------------

def request_reboot():
    layer.run('systemd-run', '--quiet', '--collect', '--unit=wc-userlayer-handback', layer.CLI, 'reboot-when-idle')


def prepare(artifact, artifact_sha256, version, signature=None, reboot=None):
    """{'state': 'ready'|'handing_back'|'failed', 'message': ...}; called on every trial."""
    import gzip
    import wc_ab
    generation = layer.current_generation()
    status = load(STATUS) or {}
    receipt = layer.RECEIPTS/f'{generation}.json'
    staged = load(BOOT_RECEIPT) or {}
    carried = load(receipt)
    if not layer.metadata_receipt(carried, generation, artifact_sha256) and layer.metadata_receipt(staged, generation, artifact_sha256):
        # Staged with carry-over; DATA lost its copy of the receipt, the boot tree has it.
        layer.RECEIPTS.mkdir(parents=True, exist_ok=True, mode=0o700)
        layer.atomic(receipt, json.dumps(staged, indent=1, sort_keys=True) + '\n')
        carried = staged
    if layer.metadata_receipt(carried, generation, artifact_sha256):
        if status.get('generation') == generation and status.get('state') in ('restaging', 'installing'):
            set_status('confirming', generation)
            REQUEST.unlink(missing_ok=True)
        return dict(state='ready', message='your changes were carried when this update was staged')
    # An older receipt means this trial must use the same bounded hand-back as
    # an updater that carried nothing. Never accept its old copy semantics merely
    # because a JSON file exists; restage the same signed image with this updater.
    mine = status if status.get('generation') == generation else {}
    if mine.get('state') in IN_PROGRESS:
        return fail(generation, 'your apps were handed back once and the update still came back without them')
    attempts = mine.get('attempts', 0) + 1 if mine.get('state') == 'preparing' else 1
    if attempts > PREPARE_ATTEMPTS:
        return fail(generation, 'preparing to keep your apps was interrupted too many times')
    try:
        index = json.loads(gzip.decompress(INDEX.read_bytes()))
        manifest = json.loads(gzip.decompress(MANIFEST.read_bytes()))
        device = wc_ab.device_state()['inactive_root']
        with wc_ab.mounted(device, 'ext4') as old:
            from_version = layer.release(old).get('WC_VERSION', 'unknown')
            try:
                layer.base_files(old)
            except ValueError:
                return fail(generation, f"can't identify your changes on {from_version}; update from "
                            f"{' or '.join(supported()) or 'a supported version'} first", from_version=from_version)
            sets = layer.package_sets(old)
            sources = collect(sets, old)
            plan = layer.preflight(index, manifest, artifact_sha256, live=old)
            nothing = empty(plan, old)
            files = carried_files(plan, old)
        report = plan['report']
        if report['state'] != 'ready':
            return fail(generation, 'update held: ' + '; '.join(c['reason'] for c in report['conflicts']
                                                               if c['id'] not in report['dropped']),
                        from_version=from_version)
        carried = dict(packages=len(plan['install']), removed=len(plan['purge']), etc=len(plan['changes']['etc']),
                       files=len([e for e in files if e in plan['changes']['files']]),
                       var=len([e for e in files if e in plan['changes']['var']]),
                       accounts=sum(len(v) for v in (plan['accounts'] or {}).values()))
        if nothing:
            receipt_for_nothing(generation, artifact_sha256, from_version)
            set_status('not_needed', generation, version=version, from_version=from_version, carried=carried)
            return dict(state='ready', message=MESSAGES['not_needed'])
        set_status('preparing', generation, version=version, from_version=from_version, carried=carried,
                   attempts=attempts, debs=sources)
        with wc_ab.mounted(device, 'ext4', writable=True) as old:
            written = install(old, generation)
        os.sync()
    except (HandbackError, ValueError, OSError, subprocess.CalledProcessError) as error:
        return fail(generation, str(error))
    request = dict(schema=1, generation=generation, artifact=str(artifact), sha256=artifact_sha256, version=version,
                   signature=signature or str(artifact) + '.sig', from_version=from_version, attempts=0, **written)
    layer.atomic(REQUEST, json.dumps(request, indent=1, sort_keys=True) + '\n')
    set_status('restarting', generation, backup=written['backup'])
    (reboot or request_reboot)()
    return dict(state='handing_back', message=MESSAGES['restarting'])


def fail(generation, reason, **fields):
    message = 'Update rolled back: ' + reason
    set_status('failed', generation, message=message, error=reason, **fields)
    return dict(state='failed', message=message)


def finish(generation=None):
    """After a commit: the hand-back, if any, is complete."""
    generation = generation or layer.current_generation()
    status = load(STATUS) or {}
    REQUEST.unlink(missing_ok=True)
    # Otherwise the console would still show the last update that was rolled back.
    (layer.ROLLBACKS/'last.json').unlink(missing_ok=True)
    if status.get('generation') == generation and status.get('state') in ('confirming', 'installing', 'restaging'):
        set_status('done', generation)


# --------------------------------------------------------------------------
# the previous slot, running this image's updater from the hand-back
# --------------------------------------------------------------------------

def wait_until_idle(poll=60):
    """Never restage while a capture or measurement holds the broker."""
    import wc_resources
    while True:
        try:
            lease = wc_resources.call(dict(op='acquire', resources=['maintenance'], owner='Keeping your apps'))
        except wc_resources.BusyError:
            time.sleep(poll)
            continue
        except Exception:
            return              # the stage itself reports an unreachable broker
        try:
            wc_resources.call(dict(op='release', token=lease['token']))
        except Exception:
            pass
        return


def updater(home, *args, run=subprocess.run):
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', WC_USERLAYER_BASES=f'{home}/base-images',
                       WC_UPDATE_FLASH=f'{home}/bin/update-alternate-partition',
                       WC_UPDATE_TRYBOOT=f'{home}/bin/tryboot-alternate', WC_UPDATE_BOOT_INFO=f'{home}/bin/boot-info',
                       WC_UPDATE_RESUMED_INSTALL='1')
    result = run(['/usr/bin/python3', '-B', f'{home}/bin/wc-update', '--json', *args],
                 capture_output=True, text=True, env=environment)
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return dict(state='failed', reason=(result.stderr.strip().splitlines() or ['no output'])[-1])


def restage(boot_state=None, run=subprocess.run, poll=60):
    request = load(REQUEST)
    if not request:
        return None
    import wc_ab
    state = (boot_state or wc_ab.boot_state)()
    if state.get('is_tryboot') or state.get('active_set') != state.get('default_set'):
        return None                                  # a trial is running; not this slot's turn
    generation = request['generation']
    status = load(STATUS) or {}
    if status.get('generation') == generation and status.get('state') in ('installing', 'confirming'):
        # Back here after the second restart: the new slot was not committed.
        last = load(layer.ROLLBACKS/'last.json') or {}
        reason = last.get('message', '').removeprefix('Update rolled back: ') if last.get('generation') == generation \
            else 'the update did not start or was not confirmed'
        REQUEST.unlink(missing_ok=True)
        return fail(generation, reason)
    request['attempts'] = request.get('attempts', 0) + 1
    if request['attempts'] > RESTAGE_ATTEMPTS:
        REQUEST.unlink(missing_ok=True)
        return fail(generation, 'staging the update again was interrupted too many times')
    layer.atomic(REQUEST, json.dumps(request, indent=1, sort_keys=True) + '\n')
    set_status('restaging', generation)
    artifact = Path(request['artifact'])
    if not artifact.is_file() or sha(artifact) != request['sha256']:
        REQUEST.unlink(missing_ok=True)
        return fail(generation, f'the downloaded update {artifact.name} is no longer on this sensor')
    wait_until_idle(poll)
    home = request['home']
    staged = updater(home, 'stage', str(artifact), '--sha256', request['sha256'], '--version', request['version'],
                     '--signature', request['signature'], run=run)
    if staged.get('state') != 'ready':
        REQUEST.unlink(missing_ok=True)
        return fail(generation, staged.get('reason') or 'staging the update again failed')
    set_status('installing', generation)
    installed = updater(home, 'install', run=run)
    if installed.get('state') != 'installing':
        # Staged, with the owner's changes; the owner finishes it from the app.
        REQUEST.unlink(missing_ok=True)
        return set_status('waiting', generation, error=installed.get('reason'))
    return load(STATUS)                             # the trial reboot is under way


def main():
    args = sys.argv[1:]
    if args == ['restage']:
        result = restage()
        print(json.dumps(result))
        return
    raise SystemExit('usage: wc_handback.py restage')


if __name__ == '__main__':
    main()

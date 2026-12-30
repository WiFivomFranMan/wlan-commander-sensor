"""Read-only storage assessment for the headless provisioning/recovery bridge.

This module cannot repair, repartition or authorize a migration. Missing health
evidence is unknown, not a health pass. An unrecognized disk is never fresh media.
"""
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess

SYS = Path('/sys')
PROC = Path('/proc')
BOARD = Path('/run/wc-board/board')
BOARD_ERROR = Path('/run/wc-board/error')


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _json_command(argv):
    # No shell, write flags, filesystem checks, mounts or unbounded subprocesses.
    result = subprocess.run(argv, capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('Storage inspection command failed: ' + argv[0])
    return json.loads(result.stdout)


def _identity(disk):
    node = SYS / 'class/block' / disk
    device = node / 'device'
    sectors = _read(node / 'size')
    return dict(device='/dev/' + disk, capacity_bytes=int(sectors) * 512 if sectors else None,
                devnum=_read(node / 'dev'), diskseq=_read(node / 'diskseq'),
                cid=_read(device / 'cid'), serial=_read(device / 'serial'),
                kind={'MMC': 'eMMC', 'SD': 'SD'}.get(_read(device / 'type'),
                     'USB' if '/usb' in str(node.resolve()) else 'unknown'))


def collect():
    """Inspect only this sensor's root disk; no arbitrary target path is accepted."""
    import os
    import wc_storage
    observed = dict(board=_read(BOARD), board_verified=not BOARD_ERROR.exists(),
                    boot_id=_read(PROC / 'sys/kernel/random/boot_id'),
                    identity=None, table=None, data_used_bytes=None,
                    filesystem_warnings=[], media_health_warnings=[], collection_errors=[])
    memory = re.search(r'^MemTotal:\s+(\d+)\s+kB$', _read(PROC / 'meminfo') or '', re.M)
    observed['memory_total_bytes'] = int(memory[1]) * 1024 if memory else None
    mounts = wc_storage.mounts()
    root = next((x for x in mounts if x['mount'] == '/'), None)
    if root is None:
        observed['collection_errors'].append('Root is not a directly inspectable block filesystem')
        return observed
    disk = wc_storage._disk(root['partition'])
    if not re.fullmatch(r'(mmcblk[0-9]+|sd[a-z]+|nvme[0-9]+n[0-9]+)', disk):
        observed['collection_errors'].append('Root disk requires a board storage adapter')
        return observed
    before = _identity(disk)
    observed['identity'] = before
    if before['kind'] == 'eMMC':
        try:
            wear = wc_storage._emmc_sysfs(disk)
            observed['emmc_wear'] = wear
            if wear and (wear.get('pre_eol') in (2, 3) or
                         any((wear.get(k) or 0) >= 11 for k in ('life_time_a', 'life_time_b'))):
                observed['media_health_warnings'].append('eMMC reserve/lifetime warning')
        except (OSError, ValueError):
            observed['collection_errors'].append('eMMC wear information unreadable')
    try:
        observed['table'] = _json_command(['sfdisk', '--json', '/dev/' + disk])
    except (OSError, ValueError, subprocess.SubprocessError):
        observed['collection_errors'].append('Partition table could not be read')
    for mount in mounts:
        if wc_storage._disk(mount['partition']) != disk:
            continue
        errors = _read(SYS / 'fs/ext4' / mount['partition'] / 'errors_count')
        if mount['remounted_read_only'] or (errors and errors.isdigit() and int(errors) > 0):
            observed['filesystem_warnings'].append(mount['mount'])
        expected_data = disk + ('p' if disk[-1].isdigit() else '') + '7'
        if mount['mount'] == '/data' and mount['partition'] == expected_data:
            try:
                usage = os.statvfs('/data')
                observed['data_used_bytes'] = (usage.f_blocks - usage.f_bfree) * usage.f_frsize
            except OSError:
                observed['collection_errors'].append('DATA usage unavailable')
    observed['identity_changed'] = before != _identity(disk)
    return observed


def assess(observed):
    """Classify evidence without granting permission to write the inspected disk."""
    import contract
    import layout
    import storage_plan
    result = dict(schema=1, protocol='storage-inspection/v1', classification='inspection_required',
                  board=observed.get('board'), identity=observed.get('identity'),
                  boot_id=observed.get('boot_id'),
                  memory_total_bytes=observed.get('memory_total_bytes'),
                  observed_root_bytes=None, proposed_layout=None, reasons=[],
                  health='not_fully_assessed', fresh_install_authorized=False,
                  proposal_scope='capacity_estimate_not_migration_preflight',
                  staging_budget_verified=False,
                  automatic_provisioning_supported=False, migration_supported=False,
                  mutation_allowed=False, recovery_boot_qualified=False,
                  next_action='inspect', collection_errors=observed.get('collection_errors', []))
    # This digest binds a report to its evidence, not to an erase authorization.
    result['observation_sha256'] = hashlib.sha256(json.dumps(
        observed, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def finish(state, reason, action):
        result.update(classification=state, next_action=action)
        result['reasons'].append(reason)
        return result

    identity = observed.get('identity') or {}
    capacity = identity.get('capacity_bytes')
    if observed.get('identity_changed'):
        return finish('device_changed', 'Disk identity changed during inspection', 'reinspect')
    if observed.get('unstable_reads') is True or observed.get('media_io_errors') is True:
        result['health'] = 'media_warning'
        return finish('media_attention', 'Storage reads are unstable or report I/O errors',
                      'preserve_readable_data_and_assess_hardware')
    if observed.get('media_health_warnings'):
        result['health'] = 'media_warning'
        return finish('media_attention', 'Storage wear reports a reserve/lifetime warning',
                      'backup_and_assess_media_replacement')
    if observed.get('filesystem_warnings'):
        result['health'] = 'filesystem_warning'
        return finish('filesystem_attention', 'Filesystem errors or a forced read-only mount were observed',
                      'read_only_backup_then_recovery_assessment')
    if observed.get('board_verified') is not True or result['board'] not in contract.BOARDS:
        return finish('board_adapter_required', 'No verified unified A/B board profile', 'use_board_recovery_adapter')
    if type(capacity) is not int or capacity <= 0 or capacity % 512:
        return finish('inspection_required', 'Actual aligned media capacity is unavailable', 'reinspect')
    if result['board'] == 'wlanpi-go' and identity.get('kind') == 'eMMC' and capacity < layout.partitions()[-1].end:
        result['profile'] = 'stock-go-compact-required'
        result['current_factory_minimum_bytes'] = layout.partitions()[-1].end
        return finish('compact_profile_required',
                      'Stock Go cannot hold the current factory image; a smaller boot artifact and compact profile must be qualified',
                      'retain_current_layout_until_compact_profile_is_qualified')
    disk = identity.get('device', '')
    if not re.fullmatch(r'/dev/(mmcblk[0-9]+|sd[a-z]+|nvme[0-9]+n[0-9]+)', disk):
        return finish('inspection_required', 'Canonical whole-disk identity is unavailable', 'reinspect')
    table = observed.get('table')
    try:
        normalized = copy.deepcopy(table)
        if type(normalized) is not dict or type(normalized.get('partitiontable')) is not dict:
            raise ValueError('No readable partition table')
        parts = normalized['partitiontable']['partitions']
        if type(parts) is not list or len(parts) != 7 or not isinstance(normalized['partitiontable'].get('id'), str):
            raise ValueError('Unrecognized partition table schema')
        separator = 'p' if disk[-1].isdigit() else ''
        for part, number in zip(parts, (1, 2, 3, 4, 5, 6, 7)):
            if type(part) is not dict:
                raise ValueError('Invalid partition record')
            if part.get('node') != f'{disk}{separator}{number}':
                raise ValueError('Partition belongs to a different disk')
            if type(part.get('start')) is not int or type(part.get('size')) is not int or part['start'] < 0 or part['size'] <= 0:
                raise ValueError('Invalid partition extent')
            if (part['start'] + part['size']) * 512 > capacity:
                raise ValueError('Partition exceeds detected capacity')
            part['node'] = '/dev/mmcblk0p' + str(number)
        contract.validate_partition_table(normalized, '/dev/mmcblk0')
        current = parts[4]['size'] * 512
    except (ValueError, TypeError, KeyError, IndexError):
        return finish('layout_attention', 'Layout is unreadable, inconsistent or unrecognized; it is not assumed blank',
                      'read_only_backup_then_board_recovery_assessment')
    result['observed_root_bytes'] = current
    used = observed.get('data_used_bytes')
    if type(used) is not int or not 0 <= used <= parts[-1]['size'] * 512:
        return finish('inspection_required', 'Measured DATA usage is needed before proposing a migration', 'measure_data_usage')
    try:
        proposal = storage_plan.plan(capacity, data_used_bytes=used, current_root_bytes=current)
    except ValueError as error:
        return finish('insufficient_space', str(error), 'retain_current_layout')
    result['proposed_layout'] = proposal
    if proposal['enlargement_available']:
        return finish('legacy_roots', 'Larger equal roots fit, but verified backup and independent recovery are required',
                      'prepare_backup_and_qualify_recovery')
    return finish('current_layout', 'No system-slot enlargement proposed; no repartitioning required', 'retain_current_layout')


def inspect():
    return assess(collect())

"""Metadata planning and internal EBR worker for unified A/B root enlargement.

Planning remains read-only and does not authorize execution. The internal worker
requires independent recovery admission and journal callbacks; no public or
physical migration dispatcher is enabled. It never delegates to a generic
whole-disk repartitioner: the primary boot map remains byte-for-byte intact.
"""
import hashlib
import json
import os
import struct


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def plan(observed):
    import wc_storage_inspection
    inspection = wc_storage_inspection.assess(observed)
    if inspection['classification'] != 'legacy_roots':
        raise ValueError('No migration plan for inspection state: ' + inspection['classification'])
    old = observed['table']['partitiontable']['partitions']
    proposed = inspection['proposed_layout']['partitions']
    # Ordinary DATA growth normally fills partition 4 already. If it does not,
    # this transaction cannot safely extend it by rewriting the primary MBR.
    for actual, target in zip(old[:4], proposed[:4]):
        if actual['start'] * 512 != target['start'] or actual['size'] * 512 != target['size'] or int(actual['type'], 16) != int(target['type'], 16):
            raise ValueError('Primary boot/extended map would change; a separate qualified recovery adapter is required')
    prefix_end = proposed[3]['start']
    metadata = []
    payloads = []
    for partition in proposed[4:]:
        # The common contract reserves one MiB before each logical filesystem.
        offset = partition['start'] - 1024**2
        if offset < prefix_end or offset % 512:
            raise ValueError('Logical partition metadata overlaps protected boot storage')
        metadata.append(dict(offset=offset, bytes=512, logical_partition=partition['number']))
        payloads.append(dict(offset=partition['start'], bytes=partition['size'], partition=partition['number']))
    for region in metadata:
        if any(region['offset'] < p['offset'] + p['bytes'] and
               region['offset'] + region['bytes'] > p['offset'] for p in payloads):
            raise ValueError('Logical partition metadata overlaps a destination filesystem')
    identity_hash = _digest(observed['identity'])
    result = dict(schema=1, protocol='storage-migration-plan/v1', execution_allowed=False,
                  inspection_sha256=inspection['observation_sha256'],
                  device_identity_sha256=identity_hash,
                  target_layout_sha256=_digest(proposed), target_layout=proposed,
                  primary_table_writes_allowed=False,
                  protected_prefix=dict(offset=0, bytes=prefix_end),
                  journal_anchor_candidate=dict(offset=proposed[0]['start'], bytes=proposed[0]['size'],
                                                partition=1, qualified=False),
                  logical_metadata_write_ranges=metadata, filesystem_write_ranges=payloads,
                  required_verifications=[
                      'verified off-device backup including boot and both roots',
                      'authenticated independent recovery boot and same-disk identity',
                      'persistent journal anchor outside all changing regions',
                      'no mounted/open changing target filesystems or active tools',
                      'exact original MBR hash before and after logical metadata writes',
                      'qualified EBR writer and per-step readback, not whole-disk repartitioning',
                      'verified payload, restored DATA, trial boot and rollback',
                  ])
    result['plan_sha256'] = _digest(result)
    return result


def logical_metadata(observed, primary):
    """Encode only the three EBR sectors for a recognized migration plan.

    All geometry is recomputed from the observation. No supplied target offsets
    or partition-script output are trusted. CHS is saturated; LBA is authoritative.
    This does not admit a disk, a backup, or a migration execution request.
    """
    proposal = plan(observed)
    if (not isinstance(primary, bytes) or len(primary) != 512
            or primary[-2:] != b'\x55\xaa'
            or primary[440:444] != bytes.fromhex('32766377')):
        raise ValueError('Recognized unified primary sector required')
    parts = proposal['target_layout']
    for index, part in enumerate(parts[:4]):
        entry = primary[446 + 16*index:462 + 16*index]
        if (entry[0] != (0x80 if index == 1 else 0)
                or entry[4] != int(part['type'], 16)
                or struct.unpack_from('<II', entry, 8) != (part['start']//512, part['size']//512)):
            raise ValueError('Primary map differs from the bound migration geometry')
    base = parts[3]['start']
    result = []

    def entry(kind, start, count):
        if not 0 < start < 2**32 or not 0 < count < 2**32:
            raise ValueError('EBR extent exceeds DOS sector encoding')
        return struct.pack('<B3sB3sII', 0, b'\xfe\xff\xff', kind, b'\xfe\xff\xff', start, count)

    for index, part in enumerate(parts[4:]):
        offset = part['start'] - 1024**2
        data = bytearray(512)
        data[446:462] = entry(0x83, 2048, part['size']//512)
        if index < 2:
            following = parts[5 + index]
            next_offset = following['start'] - 1024**2
            data[462:478] = entry(0x0f, (next_offset-base)//512,
                                  (following['size']+1024**2)//512)
        data[510:] = b'\x55\xaa'
        if {'offset': offset, 'bytes': 512, 'logical_partition': part['number']} != proposal['logical_metadata_write_ranges'][index]:
            raise ValueError('Generated EBR differs from allowed write ranges')
        result.append((offset, bytes(data)))
    return proposal, result


def _logical_metadata_binding(proposal, sectors, primary):
    """Exact intent/readback identity shared with the persistent worker."""
    return dict(protocol='migration-logical-metadata/v1',
                   plan_sha256=proposal['plan_sha256'],
                   primary_sha256=hashlib.sha256(primary).hexdigest(),
                   sectors=[dict(offset=offset, bytes=512, sha256=hashlib.sha256(data).hexdigest())
                            for offset, data in sectors])


def _write_logical_metadata(fd, observed, primary, *, claim, intent, verified, flush):
    """Internal worker for an independently admitted, exclusively held target.

    The recovery adapter must first authenticate a verified off-device backup,
    admit offline media identity/capacity and establish its durable journal.
    claim(fd) rechecks that admission. intent(binding) must durably record the
    exact map before the first write; verified(binding) records completion only
    after independent readback. flush(fd) must sync and invalidate device caches.
    A retry requires that adapter's existing bound intent, including after a
    torn EBR write. No API currently dispatches this worker on physical media.
    """
    proposal, sectors = logical_metadata(observed, primary)
    binding = _logical_metadata_binding(proposal, sectors, primary)

    def check():
        claim(fd)
        if os.pread(fd, 512, 0) != primary:
            raise ValueError('Primary boot map changed during migration')

    check()
    intent(binding)
    # Reject an identity or map change while the durable intent was committed.
    check()
    for offset, data in sectors:
        view, where = memoryview(data), offset
        while view:
            check()
            count = os.pwrite(fd, view, where)
            if count <= 0 or count > len(view):
                raise ValueError('Short logical metadata write')
            view, where = view[count:], where + count
        flush(fd)
        check()
        if os.pread(fd, 512, offset) != data:
            raise ValueError('Logical metadata readback mismatch')
    # Recheck every sector after all writes, not only immediately after its write.
    flush(fd)
    check()
    if any(os.pread(fd, 512, offset) != data for offset, data in sectors):
        raise ValueError('Final logical metadata readback mismatch')
    verified(binding)
    return binding

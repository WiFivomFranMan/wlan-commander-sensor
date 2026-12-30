"""Capacity policy only. Does not inspect, repartition or write a device."""
from dataclasses import asdict
import layout

MIB = 1024**2
GIB = 1024**3
ROOT_CAP = 8 * GIB
DATA_MIN = 4 * GIB
DATA_RESERVE = 512 * MIB
QUANTUM = 256 * MIB
MIN_GAIN = GIB


def plan(device_bytes, data_used_bytes=0, staging_bytes=0, current_root_bytes=layout.ROOT_BYTES, layout_id='unified-ab-v2'):
    if layout_id not in ('unified-ab-v2', 'airwire-stock-ab-v1'):
        raise ValueError('Unsupported board storage layout')
    for name, value in ((k, v) for k, v in locals().copy().items() if k != 'layout_id'):
        if type(value) is not int or not 0 <= value < 2**63:
            raise ValueError(name + ' must be a nonnegative integer byte count')
    if layout_id == 'airwire-stock-ab-v1':
        return dict(schema=1, dry_run=True, layout=layout_id, device_bytes=device_bytes,
                    enlargement_available=False, migration_supported=False, partitions=None,
                    runtime_limit_bytes=600*MIB, runtime_stage_reserve_bytes=256*MIB,
                    reason='AirWire keeps its exact vendor geometry and compressed-runtime updater. Pi/Go resizing and DATA package expansion do not apply.')
    if device_bytes % layout.SECTOR or current_root_bytes % MIB:
        raise ValueError('Media and root sizes must have valid alignment')
    if device_bytes > (2**32 - 1) * layout.SECTOR:
        raise ValueError('Media exceeds the supported DOS partition-table capacity; GPT adapter required')
    if current_root_bytes < layout.ROOT_BYTES:
        raise ValueError('Current roots cannot hold the supported OS payload')
    fixed = layout.partitions()[-1].start - 2 * layout.ROOT_BYTES
    reserve = max(DATA_MIN, data_used_bytes + staging_bytes + DATA_RESERVE)
    maximum = (device_bytes - fixed - reserve)//2
    candidate = min(ROOT_CAP, maximum//QUANTUM*QUANTUM)
    if maximum < current_root_bytes:
        raise ValueError('Existing data and required working space do not fit; no files will be deleted')
    root_bytes = max(current_root_bytes, candidate)
    if root_bytes - current_root_bytes < MIN_GAIN:
        root_bytes = current_root_bytes
    config, boot_a, boot_b = layout.partitions()[:3]
    root_a = layout.Partition(5, boot_b.end + MIB, root_bytes, '83', 'ROOT1FS')
    root_b = layout.Partition(6, root_a.end + MIB, root_bytes, '83', 'ROOT2FS')
    data = layout.Partition(7, root_b.end + MIB, device_bytes - root_b.end - MIB, '83', 'WCDATA')
    extended = layout.Partition(4, boot_b.end, data.end - boot_b.end, '0f', 'extended')
    return dict(schema=1, dry_run=True, device_bytes=device_bytes,
                root_bytes=root_bytes, current_root_bytes=current_root_bytes,
                data_bytes=data.size, data_required_bytes=reserve,
                enlargement_available=root_bytes > current_root_bytes,
                migration_supported=False,
                reason='Read-only plan. Phone-restorable recovery and the board migration adapter must be qualified before repartitioning.',
                partitions=[asdict(p) for p in (config, boot_a, boot_b, extended, root_a, root_b, data)])


if __name__ == '__main__':
    import argparse, json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--layout', choices=('unified-ab-v2', 'airwire-stock-ab-v1'), default='unified-ab-v2')
    parser.add_argument('--device-bytes', type=int, required=True)
    parser.add_argument('--data-used-bytes', type=int, default=0)
    parser.add_argument('--staging-bytes', type=int, default=0)
    parser.add_argument('--current-root-bytes', type=int, default=layout.ROOT_BYTES)
    args = parser.parse_args()
    print(json.dumps(plan(args.device_bytes, args.data_used_bytes, args.staging_bytes, args.current_root_bytes, args.layout), indent=2))

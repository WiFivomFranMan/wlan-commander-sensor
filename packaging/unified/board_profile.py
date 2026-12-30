"""CM4 carrier detection and strictly generated firmware configuration.

Never infer a carrier from a cached /etc/wlanpi-model or the selected DTB.
The bootstrap DT enables only common buses, leaving carrier GPIO outputs off.
"""
from pathlib import Path
import re

TREES = {'wlanpi-go': 'bcm2711-wc-go.dtb', 'wlanpi-pro': 'bcm2711-wc-pro.dtb'}


def pro_identity(sysfs=Path('/sys/class/power_supply')):
    """Require a responding on-board BQ27546, not merely an instantiated node.

    Presence is not a reliable carrier ID when a Pro's battery is disconnected.
    voltage_now is a live gauge reading; failed I2C reads raise OSError.
    """
    for supply in Path(sysfs).glob('bq27546-*'):
        try:
            compatible = (supply / 'device/of_node/compatible').read_bytes().split(b'\0')
            if b'ti,bq27546' not in compatible:
                continue
            voltage = int((supply / 'voltage_now').read_text())
            if 0 < voltage < 6000000:
                return True
        except (OSError, ValueError):
            continue
    return False


def carrier(tree=Path('/proc/device-tree')):
    """The carrier the running device tree was built for ('' when it names none)."""
    marker = Path(tree) / 'wc,carrier'
    return marker.read_bytes().rstrip(b'\0').decode() if marker.exists() else ''


def serial(tree=Path('/proc/device-tree')):
    value = (Path(tree) / 'serial-number').read_bytes().rstrip(b'\0').decode('ascii')
    if not re.fullmatch(r'[0-9a-fA-F]{8,16}', value) or int(value, 16) == 0:
        raise ValueError('invalid CM4 serial number')
    return value.lower()[-8:]


def configuration(board, unit_serial):
    if board not in TREES or not re.fullmatch(r'[0-9a-f]{8}', unit_serial) or int(unit_serial, 16) == 0:
        raise ValueError('invalid CM4 profile identity')
    return ('# Generated from live carrier identity; applies only to this CM4.\n'
            f'[cm4]\n[0x{unit_serial}]\ndevice_tree={TREES[board]}\n[all]\n')


def personalize(boot, board, unit_serial):
    """Called only after signed source validation, before installed-tree hashing."""
    from wc_ab import atomic
    boot = Path(boot)
    if board not in TREES:
        return
    tree = boot / TREES[board]
    if not tree.is_file() or tree.stat().st_size < 1024:
        raise ValueError('carrier device tree missing from update')
    if 'include wc-board.cfg' not in (boot / 'config.txt').read_text().splitlines():
        raise ValueError('boot configuration lacks carrier profile support')
    text = configuration(board, unit_serial)
    atomic(boot / 'wc-board.cfg', text)
    if (boot / 'wc-board.cfg').read_text() != text:
        raise ValueError('carrier profile readback mismatch')


def bootstrap(board, tree=Path('/proc/device-tree')):
    """Personalize a factory install once, never reconfigure an OTA trial.

    The inactive slot is prepared first. A reset during either write can repeat
    neutral detection; the profile is the only generated firmware include.
    """
    import json
    import contract
    import wc_ab as ab
    if board not in TREES:
        return False
    marker = Path(tree) / 'wc,carrier'
    carrier = marker.read_bytes().rstrip(b'\0').decode() if marker.exists() else ''
    if carrier == board:
        return False
    if carrier != 'bootstrap':
        raise ValueError('running carrier configuration does not match live hardware')
    state = ab.boot_state()
    if state['is_tryboot'] or ab.STAGED.exists():
        raise ValueError('refusing carrier reconfiguration during an update trial')
    unit_serial = serial(tree)
    for device, active in ((state['inactive_boot'], False),
                           (state['disk'] + f"p{state['active_boot_partition']}", True)):
        from contextlib import nullcontext
        context = nullcontext(Path('/boot/firmware')) if active else ab.mounted(device, 'vfat', writable=True)
        with context as boot:
            metadata = contract.load_manifest(boot / 'wc-manifest.json', board=board)
            personalize(boot, board, unit_serial)
            metadata['boot_tree_sha256'] = contract.tree_hash(boot)
            ab.atomic(boot / 'wc-manifest.json', json.dumps(metadata, indent=2) + '\n')
    ab.run('sync')
    ab.run('/usr/sbin/reboot')
    return True

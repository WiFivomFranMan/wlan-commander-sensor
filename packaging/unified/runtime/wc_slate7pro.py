"""Experimental adapter for a router that starts from USB (Slate 7 Pro). No firmware or block-device writes."""
import json
import math
from pathlib import Path
import re
import subprocess
from wc_identity import atomic
from wc_display_profiles import SLATE, profile

BOARD = 'glinet-gl-be10000'
ABI = 'wc-slate7pro-usb-dev-v1'
ABI_FILE = Path('/etc/wc-slate7pro-abi')
BOOT = Path('/run/wc-slate7pro')
SLOT_ENV = Path('/data/ab-boot/slot.env')
SLOTS = {'A': (2, 5), 'B': (3, 6)}


def installed():
    dt = Path('/proc/device-tree/compatible')
    return (ABI_FILE.is_file() and ABI_FILE.read_text().strip() == ABI and
            dt.is_file() and b'glinet,gl-be10000' in dt.read_bytes().split(b'\0'))


def identity():
    if not installed():
        raise ValueError('Slate development runtime is not installed on this board')
    value = (BOOT / 'hardware-id').read_text().strip()
    if not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('Missing verified Slate hardware identity')
    return value


def read_slot_env(path=SLOT_ENV):
    default_slot, trial_slot = 'A', None
    if path.is_file() and not path.is_symlink():
        for line in path.read_text().splitlines():
            key, _, val = line.partition('=')
            if key == 'DEFAULT_SLOT' and val in SLOTS:
                default_slot = val
            elif key == 'TRIAL_SLOT' and val in SLOTS:
                trial_slot = val
    return default_slot, trial_slot


def set_trial(slot, path=SLOT_ENV):
    if slot not in SLOTS:
        raise ValueError(f'Invalid Slate A/B slot: {slot!r}')
    default_slot, _ = read_slot_env(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(path, f'DEFAULT_SLOT={default_slot}\nTRIAL_SLOT={slot}\n')


def commit_slot(slot, path=SLOT_ENV):
    if slot not in SLOTS:
        raise ValueError(f'Invalid Slate A/B slot: {slot!r}')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(path, f'DEFAULT_SLOT={slot}\n')


def _active_from_runtime(boot_dir=BOOT, cmdline_path=Path('/proc/cmdline')):
    active, is_tryboot = 'A', False
    slot_file = boot_dir / 'active-slot'
    try_file = boot_dir / 'is-tryboot'
    if slot_file.is_file():
        val = slot_file.read_text().strip()
        if val in SLOTS:
            active = val
    if try_file.is_file():
        is_tryboot = try_file.read_text().strip() == '1'
    if cmdline_path.is_file():
        tokens = cmdline_path.read_text().split()
        for tok in tokens:
            if tok in ('wc_ab_slot=A', 'wc_ab_slot=B'):
                active = tok.split('=', 1)[1]
            elif tok == 'wc_ab_tryboot=1':
                is_tryboot = True
    return active, is_tryboot


def boot_state(boot_dir=BOOT, slot_env=SLOT_ENV, cmdline_path=Path('/proc/cmdline'), disk='/dev/sda'):
    identity()
    default_set, _ = read_slot_env(slot_env)
    active_set, is_tryboot = _active_from_runtime(boot_dir, cmdline_path)
    inactive_set = 'B' if active_set == 'A' else 'A'
    active_boot_part, _ = SLOTS[active_set]
    default_boot_part, _ = SLOTS[default_set]
    inactive_boot_part, inactive_root_part = SLOTS[inactive_set]
    return dict(
        board=BOARD,
        ab=True,
        ab_reason=None,
        active_set=active_set,
        default_set=default_set,
        inactive_set=inactive_set,
        is_tryboot=is_tryboot,
        mixed=False,
        active_boot_partition=active_boot_part,
        default_boot_partition=default_boot_part,
        disk=disk,
        inactive_boot=f'{disk}{inactive_boot_part}',
        inactive_root=f'{disk}{inactive_root_part}',
    )


def validate(value):
    if (not isinstance(value, dict) or value.get('profile') != SLATE or
            type(value.get('enabled')) is not bool or type(value.get('orientation')) is not int or
            value['orientation'] not in (0, 180) or value.get('variant') != 'mt7987a' or
            not isinstance(value.get('serial'), str) or not re.fullmatch('[0-9a-f]{32}', value['serial'])):
        raise ValueError('Invalid Slate display settings')
    if type(value.get('refresh_hz')) is not int or value['refresh_hz'] != 40:
        raise ValueError('Slate panel uses a fixed 40 Hz schedule')
    brightness = value.get('brightness', 95)
    if type(brightness) is not int or not 1 <= brightness <= 120:
        raise ValueError('Brightness must be 1–120')
    return value


def configure(enabled, panel, orientation, refresh_hz=None, brightness=None):
    import wc_display as display
    previous = display.settings() or {}
    value = validate(dict(enabled=enabled, profile=panel, orientation=orientation, variant='mt7987a',
                          serial=identity(), refresh_hz=40 if refresh_hz is None else refresh_hz,
                          brightness=previous.get('brightness', 95) if brightness is None else brightness))
    with display.maintenance():
        atomic(display.SETTINGS, json.dumps(value, indent=2) + '\n')
    return display.status()


def backlight(brightness, blank=False, sysfs=Path('/sys/class/backlight')):
    if type(brightness) is not int or not 1 <= brightness <= 120 or type(blank) is not bool:
        raise ValueError('Invalid backlight request')
    nodes = [p for p in sysfs.iterdir() if p.is_dir() and (p/'max_brightness').read_text().strip() == '120']
    if len(nodes) != 1:
        raise ValueError('Expected exactly one Slate PWM backlight')
    # Every write emits a backlight uevent that udev and PID 1 then process,
    # even when the value is unchanged; the 1 s display loop cost about 45 ms/s
    # of CPU that way. Reading the node keeps it self-correcting.
    node, value = nodes[0] / 'brightness', str(0 if blank else brightness)
    if node.read_text().strip() != value:
        node.write_text(value)


BLANK_SECONDS = 300
ACTIVITY_FRESH_SECONDS = 5


def idle_blank(activity, now, updated):
    idle = activity.get('idle_seconds') if isinstance(activity, dict) else None
    return (type(idle) in (int, float) and math.isfinite(idle) and idle >= BLANK_SECONDS and
            0 <= now - updated <= ACTIVITY_FRESH_SECONDS)

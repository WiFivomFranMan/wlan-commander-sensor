"""Shared by OS A/B and EEPROM maintenance; a corrupt journal fails closed."""
import json
from pathlib import Path

STATE = Path('/data/wlan-commander/eeprom')
TERMINAL = ('verified', 'cancelled')


def pending(state=STATE):
    pointer = state / 'active.json'
    if not pointer.exists():
        return False
    try:
        value = json.loads(pointer.read_text())
        return value['state'] not in TERMINAL
    except (OSError, ValueError, KeyError, TypeError):
        return True


def require_clear(state=STATE):
    if pending(state):
        raise ValueError('EEPROM maintenance is unfinished; verify or cancel it before an OS update')

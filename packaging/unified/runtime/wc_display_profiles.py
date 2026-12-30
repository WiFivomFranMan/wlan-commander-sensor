"""Explicit panel contracts; selecting a profile never probes arbitrary GPIOs."""
from pathlib import Path

PI = 'cuqi-mhs35'
SLATE = 'gl-be10000-st7789p3-cst3530'
PROFILES = {
    PI: dict(board='raspberry-pi-5', size=(480, 320), framebuffer='fb_ili9486',
             touch='ADS7846 Touchscreen', bus='spi0.1', axes=(4095, 4095),
             refresh=(30, 60), keyboard_height=160, toolbar_height=44),
    SLATE: dict(board='glinet-gl-be10000', size=(320, 240), framebuffer='st7789p3',
                touch='Hynitron CST353X Touchscreen', bus='0058', axes=(239, 319),
                refresh=(40,), keyboard_height=0, toolbar_height=44),
}


def profile(name):
    if name not in PROFILES:
        raise ValueError('Unknown touchscreen profile')
    return dict(PROFILES[name], profile=name)


def live_board():
    path = Path('/run/wc-board/board')
    return path.read_text().strip() if path.is_file() else 'unknown'


def current():
    return profile(SLATE if live_board() == 'glinet-gl-be10000' else PI)


def browser_geometry(info):
    # Only two installed, verified layouts are accepted, never arbitrary bounds.
    name = info.get('profile', PI)
    panel = profile(name)
    if tuple(info.get('size', panel['size'])) != panel['size']:
        raise ValueError('Browser geometry differs from the installed panel')
    return panel

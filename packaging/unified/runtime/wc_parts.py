"""The new parts of 27.1 that come in only when their board test has passed. All are off.

To turn one on, change its line to True and build. The image build reads this file (install-runtime.py,
build-image.py), and on the sensor the web service reads it and tells the console which parts are on
as it signs a browser in ("parts" beside the CSRF token). The console is built once and serves every setting.

Ship only a setting that was run: all off, or one part on by itself, or a set that got its own run.
"""
import importlib
import re

INSTALL_BUTTON = False  # Device > Software: prepare and install an update in the web console
WIFI_PAGE = False       # the Wi-Fi connection page, and the start-up Wi-Fi code that goes with it
WRITE_SPEED = False     # Storage health: how fast the card writes
CRASH_LOG = False       # keep the kernel's last words of a start that crashed

NAMES = ('install_button', 'wifi_page', 'write_speed', 'crash_log')
CRASH_ARGUMENT = 'reserve_mem=1M:4096:wcoops'


def on():
    """The names of the parts that are on."""
    return [name for name in NAMES if globals()[name.upper()]]


def management_file():
    """The management Wi-Fi code an image carries: without the page, the file of 2.1.62 as it was released."""
    return 'wc_management.py' if WIFI_PAGE else 'wc_management_2162.py'


def management():
    """That file as a module, for the tools that check a Wi-Fi card file: what they accept, the sensor reads."""
    return importlib.import_module(management_file().removesuffix('.py'))


def hidden(path):
    """An API path, without its prefix, that answers 404 because its part is off."""
    return (not WIFI_PAGE and path.startswith('/device/wifi')) or (not INSTALL_BUTTON and path == '/system/update/{step}')


def kernel_arguments(text):
    """Kernel arguments as a slot gets them: with CRASH_LOG, room for the last words after each panic=N."""
    return re.sub(r'\b(panic=\d+) ', rf'\1 {CRASH_ARGUMENT} ', text) if CRASH_LOG else text

"""Read-only spectrum hardware inventory for the portal capability surface."""
from pathlib import Path
import wc_wcn7850_spectrum
import wc_usb_spectrum
import wc_c5


def status(sysfs=Path('/sys/bus/usb/devices')):
    return {'esp_sdr': wc_c5.inventory(), 'wipry_clarity': {'present': bool(wc_usb_spectrum.devices('wipry', sysfs)),
                              'installed': Path('/usr/local/bin/wipry-streamer').is_file()},
            'wcn7850': wc_wcn7850_spectrum.capability(),
            'nxt_2000': {'present': bool(wc_usb_spectrum.devices('nxt2000', sysfs)),
                         'installed': Path('/usr/local/sbin/wc-usb-spectrum').is_file()}}

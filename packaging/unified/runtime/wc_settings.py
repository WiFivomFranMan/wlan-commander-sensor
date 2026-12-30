"""Persist front-panel settings across A/B roots and restore them before radio jobs."""
from pathlib import Path
import re
import subprocess
import sys

SETTINGS = Path('/data/settings')


INTEL = '0x8086'
WIFI_CLASS = '0x0280'


def self_managed_intel(pci=Path('/sys/bus/pci/devices')):
    """An Intel Wi-Fi card (iwlwifi: self-managed regulatory) is fitted.

    Read from PCI identity, not from `iw reg get`, so the answer does not depend
    on whether the driver has probed yet when this service runs. Every Intel
    Wi-Fi card is PCIe (M.2); there is no Intel USB Wi-Fi to miss."""
    try:
        devices = list(pci.iterdir())
    except OSError:
        return False
    for device in devices:
        try:
            if ((device / 'vendor').read_text().strip() == INTEL
                    and (device / 'class').read_text().strip().startswith(WIFI_CLASS)):
                return True
        except OSError:
            continue
    return False


def configured_country(settings=None):
    """The operator's saved regulatory country ('US', '00', ...), or None when unset."""
    try:
        text = ((settings or SETTINGS) / 'regdomain.conf').read_text()
    except (OSError, UnicodeDecodeError):
        return None
    match = re.fullmatch(r'options cfg80211 ieee80211_regdom=([A-Z]{2}|00)\s*', text)
    return match[1] if match else None


def apply(intel=None):
    intel = intel or self_managed_intel
    country = configured_country()
    if country:
        if intel():
            # Never `iw reg set` beside a self-managed Intel card: it corrupts
            # the card's own regulatory state. The country stays recorded.
            print('wc-settings: regulatory country ' + country + ' recorded; not applied with '
                  'iw reg set because a self-managed Intel card is fitted', file=sys.stderr)
        else:
            subprocess.run(['iw', 'reg', 'set', country], check=True, timeout=10)
    saved = SETTINGS / 'timezone'
    if saved.exists():
        timezone(saved.read_text().strip())


def timezone(name):
    base = Path('/usr/share/zoneinfo').resolve()
    zone = (base / name).resolve()
    if not name or not zone.is_relative_to(base) or not zone.is_file() or '..' in name.split('/'):
        raise ValueError('invalid timezone')
    subprocess.run(['timedatectl', 'set-timezone', name], check=True, timeout=15)


def main():
    if sys.argv[1:] == ['apply']:
        apply()
        return
    if len(sys.argv) >= 2 and sys.argv[1] == 'timezone':
        args = sys.argv[2:]
        if len(args) == 2 and args[0] == 'set':
            timezone(args[1])
            temporary = SETTINGS / 'timezone.new'
            temporary.write_text(args[1] + '\n')
            temporary.chmod(0o600)
            temporary.replace(SETTINGS / 'timezone')
        else:
            subprocess.run(['/opt/wlanpi-common/wlanpi-timezone.sh', *args], check=True)
        return
    raise ValueError('unknown settings operation')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)

"""Hardware-derived tool availability shared by panel and authenticated API."""
from pathlib import Path
import re
import subprocess

import wc_management
import wc_resources

TOOLS = {
    'profiler': dict(label='Profiler', executable='/opt/wlanpi-profiler/bin/profiler', modes=['AP']),
    'kismet': dict(label='Kismet', executable='/usr/bin/kismet', modes=['monitor']),
    'scanner': dict(label='Scanner', executable='/usr/bin/scandump', modes=['managed']),
    'capture': dict(label='Packet capture', executable='/usr/bin/tcpdump', modes=['monitor']),
}


def parse_phy(text):
    modes, frequencies = [], []
    in_modes = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == 'Supported interface modes:':
            in_modes = True
            continue
        if in_modes:
            if stripped.startswith('* '):
                modes.append(stripped[2:])
                continue
            in_modes = False
        match = re.match(r'\* (\d+)(?:\.0+)? MHz \[(\d+)\](.*)', stripped)
        if match:
            flags = match[3].lower()
            frequencies.append(dict(mhz=int(match[1]), channel=int(match[2]),
                                    disabled='disabled' in flags,
                                    no_ir='no ir' in flags or 'no-ir' in flags,
                                    radar='radar detection' in flags))
    return dict(modes=modes, frequencies=frequencies)


def radio_inventory(sysfs=Path('/sys'), run=subprocess.run, management=None):
    radios = []
    # The management radio carries the sensor's own link; it is never offered.
    management = wc_management.phys(sysfs) if management is None else management
    for phy in sorted((sysfs / 'class/ieee80211').glob('phy*')):
        if not re.fullmatch(r'phy[0-9]+', phy.name) or phy.name in management:
            continue
        interfaces = [p.name for p in sorted((sysfs / 'class/net').iterdir())
                      if (p / 'phy80211').exists() and (p / 'phy80211').resolve() == phy.resolve()]
        result = run(['iw', 'phy', phy.name, 'info'], capture_output=True, text=True, timeout=10)
        radio = dict(resource=phy.name, interfaces=interfaces, verified=result.returncode == 0)
        driver = phy / 'device/driver'      # which card this is: phy numbers change with every start
        if driver.exists():
            radio['driver'] = driver.resolve().name
        radio.update(parse_phy(result.stdout) if result.returncode == 0 else dict(modes=[], frequencies=[]))
        radios.append(radio)
    return radios


def catalog(radios, leases, installed, board_verified):
    result = []
    for key, tool in TOOLS.items():
        capable = [r for r in radios if r['verified'] and set(tool['modes']).issubset(r['modes'])]
        available = []
        busy = []
        for radio in capable:
            owners = [lease['owner'] for lease in leases
                      if 'maintenance' in lease['resources'] or radio['resource'] in lease['resources']
                      or 'tool-' + key in lease['resources']]
            if owners:
                busy.append(dict(resource=radio['resource'], owners=owners))
            else:
                available.append(radio['resource'])
        reason = None
        if not board_verified:
            reason = 'Hardware profile is not verified'
        elif not installed(tool['executable']):
            reason = 'Tool is not installed'
        elif not capable:
            reason = 'No radio on this sensor can do this'
        elif not available:
            reason = 'The radio is busy. Stop the tool that uses it first'
        result.append(dict(id=key, label=tool['label'], available=reason is None,
                           reason=reason, radios=[r['resource'] for r in capable],
                           free_radios=available, busy=busy))
    return result


def capabilities():
    board_path = Path('/run/wc-board/board')
    board = board_path.read_text().strip() if board_path.exists() else 'unknown'
    verified = board != 'unknown' and not Path('/run/wc-board/error').exists()
    radios = radio_inventory()
    leases = wc_resources.call(dict(op='status'))
    return dict(schema=1, board=board, profile_verified=verified, radios=radios,
                storage={'inspection_protocol': 1, 'inspection_read_only': True,
                         'automatic_provisioning_supported': False, 'migration_supported': False},
                jobs=leases, tools=catalog(radios, leases, lambda p: Path(p).is_file(), verified))

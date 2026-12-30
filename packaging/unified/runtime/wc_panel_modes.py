"""Front-panel mode choices backed by the transactional network controller."""
import json
from pathlib import Path
import secrets

import wc_capabilities
import wc_modes

SETTINGS = Path('/data/settings/network-modes.json')
LABELS = {'classic': 'Classic', 'hotspot': 'Hotspot', 'wconsole': 'Wi-Fi Console',
          'server': 'Server', 'bridge': 'Bridge'}


def configuration(mode):
    if mode == 'classic':
        return {'mode': 'classic'}
    saved = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    if mode in saved:
        return dict(saved[mode], mode=mode)
    spec = {'mode': mode}
    network = Path('/sys/class/net')
    wired = sorted(p.name for p in network.iterdir() if p.name.startswith(('eth', 'en'))
                   and not (p / 'phy80211').exists())
    if mode in ('bridge', 'server'):
        if not wired:
            raise ValueError('Connect a wired Ethernet interface first')
        spec['ethernet'] = 'eth0' if 'eth0' in wired else wired[0]
    if mode == 'bridge':
        tethers = [name for name in ('eth1', 'usb1') if name != spec['ethernet'] and (network / name).exists()]
        if not tethers:
            raise ValueError('Connect phone USB tethering first; usb0 stays for management')
        spec['tethers'] = tethers
    else:
        inventory = wc_capabilities.capabilities()
        choices = [dict(r, interfaces=[name for name in r['interfaces'] if name != 'wcap0'])
                   for r in inventory['radios'] if r['verified'] and 'AP' in r['modes']]
        choices = [r for r in choices if r['interfaces']]
        # Reuse the current mode's radio, or a free radio. Never take a capture's radio.
        choices = [r for r in choices if not any(r['resource'] in job['resources'] and job.get('job') != 'network-mode'
                                                 for job in inventory['jobs'])]
        if choices:
            spec.update(interface=choices[0]['interfaces'][0], frequency=2437,
                        ssid='Commander_' + mode, passphrase=secrets.token_urlsafe(12))
        elif mode != 'server':
            raise ValueError('No free AP-capable radio; stop its owning job first')
        if mode in ('wconsole', 'server'):
            serial = sorted([*Path('/dev').glob('ttyUSB*'), *Path('/dev').glob('ttyACM*')])
            if serial:
                spec.update(serial=str(serial[0]), baud=9600)
            elif mode == 'wconsole':
                raise ValueError('Connect a USB serial console adapter first')
    # Validate before saving defaults; activation still revalidates connected hardware.
    from wc_mode_plan import plan
    plan(spec)
    saved[mode] = spec
    wc_modes.atomic(SETTINGS, json.dumps(saved, indent=2) + '\n')
    return spec


def menu(g_vars):
    from fpms.modules.pages.alert import Alert
    from fpms.modules.pages.pagedtable import PagedTable
    alert = Alert(g_vars)
    table = PagedTable(g_vars)

    def change(mode):
        if g_vars['result_cache']:
            return
        g_vars['disable_keys'] = True
        alert.display_popup_alert(g_vars, 'Changing mode...')
        try:
            result = wc_modes.call(dict(op='change', config=configuration(mode)))
            g_vars['current_mode'] = result['mode']
            alert.display_alert_info(g_vars, LABELS[mode] + ' mode active.', title='Mode')
        except (ValueError, OSError) as error:
            alert.display_alert_error(g_vars, str(error))
        finally:
            g_vars['disable_keys'] = False
            g_vars['drawing_in_progress'] = False
            g_vars['result_cache'] = True
            g_vars['display_state'] = 'page'

    def status():
        try:
            value = wc_modes.call(dict(op='status'))
            lines = ['Mode: ' + value['mode']]
            if value['error']:
                lines += [value['error']]
            table.display_list_as_paged_table(g_vars, lines, title='Network mode')
        except (ValueError, OSError) as error:
            alert.display_alert_error(g_vars, str(error))

    def credentials():
        try:
            spec = wc_modes.call(dict(op='credentials'))
            lines = ['SSID: ' + (spec.get('ssid') or 'No wireless AP'), 'Key: ' + (spec.get('passphrase') or '-')]
            table.display_list_as_paged_table(g_vars, lines, title='Wi-Fi access')
        except (ValueError, OSError) as error:
            alert.display_alert_error(g_vars, str(error))

    entries = [{'name': 'Status', 'action': status}, {'name': 'SSID/Passphrase', 'action': credentials}]
    for mode, label in LABELS.items():
        options = []
        if mode == 'server':
            options.append({'name': 'Isolated LAN only', 'action': lambda: alert.display_alert_info(g_vars, 'Server enables wired DHCP. Use an isolated lab network.')})
        options.append({'name': 'Confirm', 'action': lambda mode=mode: change(mode)})
        entries.append({'name': label, 'action': options})
    return {'name': 'Modes', 'action': entries}

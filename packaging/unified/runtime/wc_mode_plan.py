"""Validated networkd plans for legacy WLAN Pi modes; USB management is excluded."""
import ipaddress
import re

import wc_management

MODES = ('classic', 'hotspot', 'wconsole', 'server', 'bridge')
AP_INTERFACE = 'wcap0'
BRIDGE = 'wcbr0'


def interface(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', value):
        raise ValueError('invalid network interface')
    if value in ('usb0', 'lo', AP_INTERFACE, BRIDGE) or value in wc_management.interfaces():
        raise ValueError('management and runtime interfaces cannot be selected')
    return value


def plan(spec):
    if not isinstance(spec, dict) or set(spec) - {'mode', 'interface', 'ethernet', 'tethers', 'ssid', 'passphrase', 'frequency', 'serial', 'baud', 'dns'}:
        raise ValueError('unknown mode configuration field')
    mode = spec.get('mode')
    if mode not in MODES:
        raise ValueError('unsupported network mode')
    result = dict(mode=mode, persistent=mode != 'server', network_files={}, resources=['network'],
                  affected=[], hostapd=None, serial=None, tftp=False)
    if mode == 'classic':
        return result
    files = result['network_files']
    wired = interface(spec['ethernet']) if spec.get('ethernet') else None
    if mode in ('bridge', 'server') and not wired:
        raise ValueError('this mode requires a wired interface')
    if mode == 'bridge':
        tethers = spec.get('tethers')
        if not isinstance(tethers, list) or not 1 <= len(tethers) <= 2:
            raise ValueError('select one or two phone tether interfaces')
        members = [wired, *(interface(v) for v in tethers)]
        if len(set(members)) != len(members):
            raise ValueError('bridge members must be distinct')
        files['05-wc-mode-bridge.netdev'] = f'[NetDev]\nName={BRIDGE}\nKind=bridge\n\n[Bridge]\nSTP=yes\n'
        files['05-wc-mode-bridge.network'] = f'[Match]\nName={BRIDGE}\n\n[Network]\nDHCP=no\nLinkLocalAddressing=no\n'
        for member in members:
            files[f'05-wc-mode-{member}.network'] = f'[Match]\nName={member}\n\n[Network]\nBridge={BRIDGE}\nDHCP=no\nLinkLocalAddressing=no\n'
        result['affected'] = members + [BRIDGE]
        return result
    dns = spec.get('dns', ['208.67.222.222', '1.1.1.1'])
    if not isinstance(dns, list) or not 1 <= len(dns) <= 3:
        raise ValueError('one to three DNS addresses are required')
    dns = [str(ipaddress.IPv4Address(address)) for address in dns]

    def server_network(name, subnet, masquerade=False):
        text = f'[Match]\nName={name}\n\n[Network]\nAddress={subnet}.1/24\nDHCP=no\nDHCPServer=yes\nConfigureWithoutCarrier=yes\nLinkLocalAddressing=no\nIPv6AcceptRA=no\nIPv4Forwarding=yes\n'
        if masquerade:
            text += 'IPMasquerade=ipv4\n'
        text += '\n[DHCPServer]\nPoolOffset=100\nPoolSize=101\nDefaultLeaseTimeSec=1d\nMaxLeaseTimeSec=1d\nEmitDNS=yes\nDNS=' + ' '.join(dns) + '\n'
        return text

    if mode == 'server':
        files[f'05-wc-mode-{wired}.network'] = server_network(wired, '172.16.42')
        result['affected'].append(wired)
        result['tftp'] = True
    # Server supports wired-only operation. Other modes require an AP radio.
    if mode != 'server' or spec.get('interface'):
        source = interface(spec.get('interface'))
        frequency = spec.get('frequency', 2437)
        if not isinstance(frequency, int) or frequency not in range(2412, 2473, 5):
            raise ValueError('these compatibility modes require a supported 2.4 GHz channel')
        ssid = spec.get('ssid', 'Commander_' + mode)
        key = spec.get('passphrase')
        if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
            raise ValueError('SSID must contain 1–32 bytes')
        if not isinstance(key, str) or not 8 <= len(key) <= 63 or any(ord(c) < 32 or ord(c) > 126 for c in key):
            raise ValueError('passphrase must contain 8–63 printable ASCII characters')
        result['source_interface'] = source
        result['frequency'] = frequency
        result['affected'].append(AP_INTERFACE)
        result['hostapd'] = (f'interface={AP_INTERFACE}\ndriver=nl80211\nctrl_interface=/run/wc-modes/hostapd\n'
                             f'ssid2={ssid.encode().hex()}\nhw_mode=g\nchannel={(frequency - 2407) // 5}\n'
                             f'wpa=2\nwpa_key_mgmt=WPA-PSK\nrsn_pairwise=CCMP\nwpa_passphrase={key}\n'
                             'auth_algs=1\nwmm_enabled=1\nieee80211n=1\n')
        files['05-wc-mode-ap.network'] = server_network(AP_INTERFACE, '172.16.43', mode == 'hotspot')
    if mode in ('wconsole', 'server') and spec.get('serial'):
        serial = spec['serial']
        if not isinstance(serial, str) or not re.fullmatch(r'/dev/(ttyUSB[0-9]+|ttyACM[0-9]+)', serial):
            raise ValueError('select a USB serial adapter, not the carrier control UART')
        baud = spec.get('baud', 9600)
        if type(baud) is not int or baud not in (2400, 4800, 9600, 19200, 38400, 57600, 115200):
            raise ValueError('unsupported console baud rate')
        result['serial'] = dict(device=serial, baud=baud)
    if mode == 'wconsole' and not result['serial']:
        raise ValueError('Wi-Fi Console requires a USB serial adapter')
    return result


def serial_config(serial, address, port=3000):
    import json
    # JSON string quoting is also valid YAML and keeps values out of YAML syntax.
    accepter = f'telnet(rfc2217),tcp,{ipaddress.IPv4Address(address)},{int(port)}'
    connector = f'serialdev,{serial["device"]},{serial["baud"]}n81,local'
    return 'connection: &commander_console\n  accepter: ' + json.dumps(accepter) + '\n  connector: ' + json.dumps(connector) + '\n'


def console_config(serial, address):
    """Retain WLAN Pi's documented per-adapter/baud TCP ports, plus RFC2217 3000."""
    configs = [serial_config(serial, address)]
    for index in range(8):
        for base, baud in ((2400, 2400), (4800, 4800), (9600, 9600), (19200, 19200), (38400, 38400), (11520, 115200)):
            port = base + index + 1
            config = serial_config(dict(device=f'/dev/ttyUSB{index}', baud=baud), address, port)
            configs.append(config.replace('&commander_console', '&console_' + str(port)))
        port = 2001 + index
        config = serial_config(dict(device=f'/dev/ttyACM{index}', baud=9600), address, port)
        configs.append(config.replace('&commander_console', '&console_' + str(port)))
    return '\n'.join(configs)

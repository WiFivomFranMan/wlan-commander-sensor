"""Wired neighbor inventory from lldpd; refresh on netlink events, never syslog."""
import argparse
import json
from pathlib import Path
import re
import select
import socket
import subprocess
import time

RUNTIME = Path('/run/wlanpi-networkinfo')
NET = Path('/sys/class/net')


def read(path, default=''):
    try:
        return path.read_text().strip()
    except OSError:
        return default


def wired_interfaces(net=NET):
    return sorted((p.name for p in net.iterdir() if
                   re.fullmatch(r'(?:eth|en)[a-zA-Z0-9_.-]*', p.name) and
                   not (p / 'phy80211').exists() and read(p / 'carrier') == '1'),
                  key=lambda name: (name != 'eth0', name))


def neighbors(text, interfaces):
    """Keep protocol/interface boundaries and never display expired or wireless peers."""
    records = []
    current = None
    for line in text.splitlines():
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        parts = key.split('.', 2)
        if len(parts) != 3 or parts[0] != 'lldp':
            continue
        _, interface, field = parts
        if field == 'via':
            current = {'interface': interface, 'via': value}
            records.append(current)
        elif current is not None and current['interface'] == interface:
            current.setdefault(field, []).append(value)
    result = {'LLDP': [], 'CDP': []}
    fields = [('chassis.name', 'Name'), ('port.ifname', 'Port'), ('port.descr', 'Port description'),
              ('chassis.mgmt-ip', 'IP'), ('vlan.vlan-id', 'VLAN'), ('chassis.descr', 'Model')]
    for record in records:
        protocol = record['via']
        if record['interface'] not in interfaces or protocol not in result:
            continue
        lines = ['Interface: ' + record['interface']]
        for key, label in fields:
            for value in record.get(key, []):
                value = ''.join(c for c in value if c.isprintable())[:512]
                lines.append(label + ': ' + value)
        result[protocol].extend(lines)
    return result


def refresh(directory=RUNTIME, net=NET):
    interfaces = wired_interfaces(net)
    try:
        response = subprocess.run(['lldpcli', '-f', 'keyvalue', 'show', 'neighbors', 'details'],
                                  check=True, capture_output=True, text=True, timeout=5)
        inventory = neighbors(response.stdout, interfaces)
    except (OSError, subprocess.SubprocessError):
        inventory = {'LLDP': [], 'CDP': []}
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for protocol, lines in inventory.items():
        path = directory / (protocol.lower() + 'neigh.txt')
        temporary = path.with_suffix('.new')
        temporary.write_text('\n'.join(lines or ['No neighbour']) + '\n')
        temporary.chmod(0o600)
        temporary.replace(path)
    return inventory


def ipconfig(net=NET, leases=Path('/run/systemd/netif/leases')):
    interfaces = wired_interfaces(net)
    if not interfaces:
        return 'No wired link\n'
    name = interfaces[0]
    def query(*args):
        return json.loads(subprocess.check_output(['ip', '-j', *args], text=True, timeout=5))
    address = query('address', 'show', 'dev', name)[0]
    ipv4 = next((a for a in address['addr_info'] if a['family'] == 'inet'), {})
    routes = query('-4', 'route', 'show', 'default', 'dev', name)
    lease = dict(line.split('=', 1) for line in read(leases / str(address['ifindex'])).splitlines()
                 if '=' in line and not line.startswith('#'))
    lines = ['Interface: ' + name, 'IP: ' + ipv4.get('local', '-'),
             'Subnet: /' + str(ipv4.get('prefixlen', '-')),
             'DG: ' + next((r['gateway'] for r in routes if 'gateway' in r), '-')]
    lines.extend('DNS: ' + value for value in lease.get('DNS', '').split())
    if lease.get('ADDRESS') == ipv4.get('local') and lease.get('SERVER_ADDRESS'):
        lines.append('DHCP server address: ' + lease['SERVER_ADDRESS'])
        if lease.get('DOMAINNAME'):
            lines.append('Domain: ' + lease['DOMAINNAME'])
    else:
        lines.append('DHCP: server not detected')
    for field, label in [('speed', 'Speed'), ('duplex', 'Duplex'), ('address', 'MAC'), ('mtu', 'MTU')]:
        lines.append(label + ': ' + read(net / name / field, '-'))
    return '\n'.join(lines) + '\n'


def serve():
    # RTMGRP_LINK, IPV4_IFADDR and IPV4_ROUTE. Timer refresh also reflects LLDP TTL
    # expiry/new advertisements when no interface event occurs.
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as events:
        events.bind((0, 1 | 0x10 | 0x40))
        while True:
            refresh()
            if select.select([events], [], [], 15)[0]:
                events.recv(65536)
                time.sleep(.2)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('daemon', 'ipconfig', 'refresh'))
    action = parser.parse_args().action
    if action == 'daemon':
        serve()
    elif action == 'ipconfig':
        print(ipconfig(), end='')
    else:
        refresh()

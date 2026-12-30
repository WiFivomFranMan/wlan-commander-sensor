"""Source-specific routes for bounded STA transfers, with durable recovery."""
from contextlib import contextmanager
import ipaddress
import json
from pathlib import Path
import subprocess


def call(args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=10)


def dhcp_hook(path, lease):
    # dhcpcd invokes this private hook after configuring the address. Recording
    # environment values as JSON avoids daemon control-socket/version differences.
    program='''#!/usr/bin/python3
import json,os
from pathlib import Path
if os.environ.get('reason') in ('BOUND','RENEW','REBIND','REBOOT'):
 p=Path(LEASE)
 value={'interface':os.environ.get('interface'),'source':os.environ.get('new_ip_address'),
        'routers':os.environ.get('new_routers','').split()[:16]}
 temporary=p.with_suffix('.new')
 with temporary.open('w') as stream:
  os.fchmod(stream.fileno(),0o600);json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
 os.replace(temporary,p)
'''.replace('LEASE',repr(str(lease)))
    Path(path).write_text(program);Path(path).chmod(0o700)


def router(interface, network, lease):
    path=Path(lease)
    if path.stat().st_size>4096:
        raise ValueError('Invalid station DHCP lease')
    value=json.loads(path.read_text())
    if value.get('interface')!=interface or value.get('source')!=str(network.ip):
        raise ValueError('DHCP gateway does not match the station address')
    for word in value.get('routers',[]):
        address = ipaddress.IPv4Address(word)
        if not (address.is_loopback or address.is_multicast or address.is_unspecified) and address in network.network and address not in (network.ip, network.network.network_address,
                                                         network.network.broadcast_address):
            return str(address)
    raise ValueError('The station DHCP gateway is outside its acquired subnet')


def _description(value):
    source = str(ipaddress.IPv4Address(value['source']))
    target = str(ipaddress.IPv4Address(value['target']))
    table, priority = value['table'], value['priority']
    if type(table) is not int or not 40000 <= table < 41000 or priority != table - 20000:
        raise ValueError('Invalid transfer routing reservation')
    interface = value['interface']
    import re
    if not isinstance(interface, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', interface):
        raise ValueError('Invalid transfer interface')
    gateway = str(ipaddress.IPv4Address(value['gateway'])) if value.get('gateway') else None
    route = ['table', str(table), target + '/32']
    if gateway:
        route += ['via', gateway]
    route += ['dev', interface, 'src', source]
    if gateway:
        route += ['onlink']
    rule = ['priority', str(priority), 'from', source + '/32', 'to', target + '/32', 'table', str(table)]
    return source, target, route, rule


def restore(value):
    """Remove only this reservation's rule and route; tolerate prior cleanup."""
    source, target, route, rule = _description(value)
    rules = json.loads(call(['ip', '-j', '-4', 'rule', 'show']).stdout)
    for row in rules:
        if row.get('priority') != value['priority']:
            continue
        if (str(row.get('table')) != str(value['table']) or
                row.get('src') not in (source, source + '/32') or
                row.get('dst') not in (target, target + '/32')):
            raise ValueError('Transfer routing rule changed; refusing to remove another owner\'s rule')
        call(['ip', '-4', 'rule', 'del', *rule])
    # Query all tables: ip route show table N returns an error if N is empty.
    routes = json.loads(call(['ip', '-j', '-4', 'route', 'show', 'table', 'all']).stdout)
    for row in routes:
        if str(row.get('table')) != str(value['table']) or row.get('dst') not in (target, target + '/32'):
            continue
        if (row.get('dev') != value['interface'] or row.get('prefsrc') != source or
                row.get('gateway') != value.get('gateway')):
            raise ValueError('Transfer route changed; refusing to remove another owner\'s route')
        call(['ip', '-4', 'route', 'del', *route])


@contextmanager
def transfer_route(interface, address, target, receipt, lease=None):
    network = ipaddress.IPv4Interface(address)
    destination = ipaddress.IPv4Address(target)
    if destination.is_loopback or destination.is_multicast or destination.is_unspecified:
        raise ValueError('Select a unicast Wi-Fi transfer endpoint')
    gateway = None if destination in network.network else router(interface, network, lease)
    rules = json.loads(call(['ip', '-j', '-4', 'rule', 'show']).stdout)
    routes = json.loads(call(['ip', '-j', '-4', 'route', 'show', 'table', 'all']).stdout)
    occupied = {str(row.get('table')) for row in [*rules, *routes]}
    priorities = {row.get('priority') for row in rules}
    table = next((n for n in range(40000, 41000) if str(n) not in occupied and n - 20000 not in priorities), None)
    if table is None:
        raise ValueError('No private routing table is available for this transfer')
    value = dict(source=str(network.ip), target=str(destination), gateway=gateway,
                 interface=interface, table=table, priority=table - 20000)
    _, _, route, rule = _description(value)
    receipt = Path(receipt)
    recovery = json.loads(receipt.read_text())
    if recovery['interface'] != interface or recovery.get('transfer_route'):
        raise ValueError('Transfer routing requires its current radio recovery receipt')
    from wc_identity import atomic
    recovery['transfer_route'] = value
    atomic(receipt, json.dumps(recovery))  # Record before either kernel mutation.
    try:
        call(['ip', '-4', 'route', 'add', *route])
        call(['ip', '-4', 'rule', 'add', *rule])
        yield value
    finally:
        restore(value)

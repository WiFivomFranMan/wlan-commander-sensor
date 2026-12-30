#!/usr/bin/python3
"""The console's Wi-Fi page: see and change the network a sensor is managed over.

Only a board whose own link is a radio has it (wc_management: the Cubie A7Z and A7S), and only that radio is
touched. No scan, capture, test or spectrum tool is ever offered it, and no monitor interface is made on it.

A change is a trial, because the owner often sits on the connection being changed:

1. `join` reserves the radio and starts wc-wifi-change.service. The saved network is not written.
2. The service points wpa_supplicant at the new network's file, which is in /run only, and waits for the
   network and an address. Any failure brings the saved network back.
3. Then it waits for a signed-in browser to say `keep`. The page says it by itself: a page that reaches the
   sensor again has proved the new network. No answer in CONFIRM_SECONDS brings the saved network back.
4. Only `keep` writes /data/settings. A power cut at any time before it starts with the old network, because
   /run is empty then. The service's ExecStopPost (`restore`) covers a trial that is stopped or crashes.

The passphrase goes from the request to a file only root can read. Nothing here prints or returns it.
"""
import json
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time

import wc_management
import wc_resources
import wc_settings

UNIT = 'wc-wifi-change.service'
CONTROL = Path('/run/wpa_supplicant')
LEASES = Path('/run/systemd/netif/leases')
SWITCH_AFTER = 3        # the browser gets its answer before its connection goes
JOIN_SECONDS = 45
ADDRESS_SECONDS = 30
CONFIRM_SECONDS = 300
LOST_SECONDS = 45
RETURN_SECONDS = 60
ANSWER_SECONDS = 8
START_SECONDS = 30      # from the request until systemd has the service
UNDER_WAY = ('starting', 'joining', 'address', 'joined', 'returning')
# Ways in that stay when the Wi-Fi network changes.
OTHER_WAYS = ('usb', 'ethernet', 'bluetooth', 'screen')
INTERNET_HOST = 'wlancommander.com'     # the host the update check asks anyway

_scan = threading.Lock()
_join = threading.Lock()


def _file(name):
    return wc_management.RUNTIME / name


def _write(name, value):
    path = _file(name)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{name}.{os.getpid()}.{threading.get_ident()}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(value if isinstance(value, str) else json.dumps(value))
    os.replace(temporary, path)


def _read(name):
    try:
        value = json.loads(_file(name).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


# --- wpa_supplicant -------------------------------------------------------------------------------------------

def unescape(text):
    """The bytes of a name as wpa_supplicant prints it: \\xNN, \\", \\\\, \\n and so on."""
    short = {'n': b'\n', 'r': b'\r', 't': b'\t', 'e': b'\x1b', '"': b'"', '\\': b'\\'}
    return b''.join(bytes.fromhex(hexed) if hexed else short.get(letter, letter.encode()) if letter else plain.encode()
                    for hexed, letter, plain in re.findall(r'\\x([0-9a-fA-F]{2})|\\(.)|([^\\]+)', text, re.S))


def fields(text):
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


class Supplicant:
    """One conversation with the running wpa_supplicant."""
    def __init__(self, interface, who='ask-'):
        wc_management.RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = _file(who + secrets.token_hex(4))
        self.heard = []
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self.socket.bind(str(self.path))
            self.socket.connect(str(CONTROL / interface))
        except OSError:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self):
        try:
            self.socket.send(b'DETACH')
        except OSError:
            pass
        self.socket.close()
        self.path.unlink(missing_ok=True)

    def _receive(self, deadline):
        self.socket.settimeout(max(.01, deadline - time.monotonic()))
        return self.socket.recv(65536).decode('utf-8', 'replace')

    def ask(self, command, seconds=5):
        self.socket.settimeout(seconds)
        self.socket.send(command.encode())
        deadline = time.monotonic() + seconds
        while True:
            text = self._receive(deadline)
            if not text.startswith('<'):
                return text
            self.heard.append(text)

    def listen(self, seconds):
        """The events of the next `seconds`, or fewer: it returns as soon as there is one."""
        if not self.heard:
            try:
                self.heard.append(self._receive(time.monotonic() + seconds))
            except TimeoutError:
                pass
        heard, self.heard = self.heard, []
        return [text.partition('>')[2] for text in heard]


def reload():
    """wpa_supplicant leaves the network it is on, reads its file again and joins what is in there."""
    found = sorted(wc_management.interfaces())
    try:
        with Supplicant(found[0]) as supplicant:
            if supplicant.ask('RECONFIGURE').strip() == 'OK':
                return
    except (OSError, IndexError):
        pass
    subprocess.run(['systemctl', 'restart', 'wc-management-wifi.service'], capture_output=True, timeout=30)


# --- What is in range -----------------------------------------------------------------------------------------

def shown(raw):
    """A name for people. Anybody can put anything in one, so signs that are no text are replaced."""
    text = raw.decode('utf-8', 'replace')
    return ''.join(c if c.isprintable() or c == '\u200d' else '\ufffd' for c in text)


def kind(flags):
    """open, password, enterprise or old: what a network asks for, from wpa_supplicant's flags."""
    if 'WEP' in flags:
        return 'old'
    if re.search(r'PSK|SAE', flags):
        return 'password'
    if re.search(r'EAP|OSEN|FILS|DPP', flags):
        return 'enterprise'
    return 'open'


def protection(flags):
    names = [name for name, sign in (('WPA3', 'SAE'), ('WPA2', r'(WPA2|RSN)-[^\]]*PSK')) if re.search(sign, flags)]
    return ' and '.join(reversed(names)) or ('WPA' if 'PSK' in flags else 'Encrypted' if 'OWE' in flags else '')


def band(mhz):
    return '2.4' if mhz < 3000 else '5' if mhz < 5925 else '6'


def grouped(stations, here=None):
    """One line per network, strongest first; access points with the same name and kind are one network."""
    found, hidden = {}, 0
    for station in stations:
        raw, flags = station['name'], station['flags']
        if not raw.strip(b'\0'):
            hidden += 1
            continue
        entry = found.setdefault((raw, kind(flags)), dict(
            id=raw.hex(), name=shown(raw), kind=kind(flags), signal_dbm=-200, bands=set(), protection=set(), access_points=0))
        entry['access_points'] += 1
        entry['signal_dbm'] = max(entry['signal_dbm'], station['level'])
        entry['bands'].add(band(station['mhz']))
        entry['protection'].update(protection(flags).split(' and '))
        entry['connected'] = entry.get('connected', False) or station['bssid'] == here
    listed = [dict(entry, bands=sorted(entry['bands'], key=float),
                   protection=' and '.join(sorted(entry['protection'] - {''}))) for entry in found.values()]
    return sorted(listed, key=lambda entry: -entry['signal_dbm']), hidden


def stations(supplicant):
    # One at a time: a reply holds 4 KB, and the list of a busy building does not fit in one.
    result, ask = [], 'FIRST'
    for _ in range(500):
        station = fields(supplicant.ask(f'BSS {ask} MASK=0x1a87'))
        if 'id' not in station:
            break
        ask = 'NEXT-' + station['id']
        if int(station.get('age', 0)) <= 60:
            result.append(dict(bssid=station['bssid'], mhz=int(station['freq']), level=int(station['level']),
                               flags=station.get('flags', ''), name=unescape(station.get('ssid', ''))))
    return result


def scan():
    interface, _ = radio()
    if (change() or {}).get('under_way'):
        raise wc_resources.BusyError('The sensor is changing its Wi-Fi network. Wait until that is finished.')
    with _scan, _supplicant(interface) as supplicant:
        supplicant.ask('ATTACH')
        for _ in range(5):
            answer = supplicant.ask('SCAN').strip()
            if answer in ('OK', 'FAIL-BUSY'):       # busy: it is looking already
                break
            time.sleep(1)
        else:
            raise ValueError('The sensor’s Wi-Fi radio could not look for networks. Wait a moment, then try again.')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if any(event.startswith('CTRL-EVENT-SCAN-RESULTS') for event in supplicant.listen(deadline - time.monotonic())):
                break
        here = fields(supplicant.ask('STATUS'))
        networks, hidden = grouped(stations(supplicant), here.get('bssid') if here.get('wpa_state') == 'COMPLETED' else None)
    return dict(networks=networks, hidden=hidden)


# --- Where the sensor is --------------------------------------------------------------------------------------

def supported():
    return bool(wc_management.driver())


def radio():
    """(interface, phy) of the management radio, or a refusal in words."""
    if not supported():
        raise ValueError('This sensor is not managed over Wi-Fi. Its radios are for measuring. Use Ethernet or the USB cable.')
    interfaces, phys = sorted(wc_management.interfaces()), sorted(wc_management.phys())
    if len(interfaces) != 1 or len(phys) != 1:
        raise ValueError('The sensor’s own Wi-Fi radio did not start. Restart the sensor, then try again.')
    return interfaces[0], phys[0]


def _supplicant(interface):
    try:
        return Supplicant(interface)
    except OSError:
        raise ValueError('The sensor’s Wi-Fi is still starting. Wait a moment, then try again.') from None


def _addresses(scopes=('global', 'host')):
    """[(interface, address, is it up)] of every address someone could use."""
    links = json.loads(subprocess.run(['ip', '-j', 'address'], check=True, capture_output=True, text=True, timeout=5).stdout)
    return [(link['ifname'], address['local'], 'LOWER_UP' in link.get('flags', []))
            for link in links for address in link.get('addr_info', [])
            if address.get('scope') in scopes and address.get('local')]


def way(interface, management):
    if interface in management:
        return 'wifi'
    return {'usb0': 'usb', 'pan0': 'bluetooth', 'lo': 'screen', 'tailscale0': 'tailscale'}.get(
        interface, 'ethernet' if re.match(r'eth|en', interface) else 'other')


def arrived(ingress, addresses=None, management=None):
    """How this browser reaches the sensor, from the address nginx accepted its connection on."""
    try:
        wanted = ipaddress.ip_address(ingress.partition('%')[0])
    except ValueError:
        return 'other'
    if wanted.is_link_local:
        # A browser may take fe80:: for the sensor's .local name. It says which cable it came in on, although
        # it is no address to give to anybody.
        addresses = _addresses(('link',))
    management = wc_management.interfaces() if management is None else management
    for interface, address, _up in _addresses() if addresses is None else addresses:
        if ipaddress.ip_address(address) == wanted:
            return way(interface, management)
    return 'other'


def country(default=Path('/sys/module/cfg80211/parameters/ieee80211_regdom')):
    """Whose rules decide which channels this radio may use: the owner's choice, or the image's own."""
    chosen = wc_settings.configured_country()
    if not chosen:
        try:
            chosen = default.read_text().strip()
        except OSError:
            pass
    return chosen if chosen and chosen != '00' else None


def working():
    """Whether the service of a change still runs, its cleanup included."""
    try:
        found = subprocess.run(['systemctl', 'is-active', UNIT], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True             # a sensor this busy is most likely busy with it
    return found not in ('inactive', 'failed')


def change(clock=time.monotonic):
    """The change under way, or the last one since the sensor started."""
    state = _read('change.json')
    if state is None:
        return None
    if state['state'] in UNDER_WAY and clock() - state.get('started', 0) > START_SECONDS and not working():
        # The service writes its end before it goes, and may have done both since the file was read.
        latest = _read('change.json')
        if latest == state:
            # A cleanup that was killed itself. Without this every later change was refused until a restart.
            state.update(state='returned', reason='stopped', address=None, deadline=None, ended=state.get('started', 0))
        elif latest is None:
            return None
        else:
            state = latest
    seconds = lambda name: max(0, round(abs(clock() - state[name]))) if state.get(name) is not None else None
    left = max(0, round(state['deadline'] - clock())) if state.get('deadline') is not None else None
    result = {key: state.get(key) for key in ('id', 'state', 'name', 'previous', 'reason', 'address', 'internet', 'from')}
    return dict(result, under_way=state['state'] in UNDER_WAY, seconds_left=left, ended_seconds=seconds('ended'))


def link(interface):
    with Supplicant(interface) as supplicant:
        status = fields(supplicant.ask('STATUS'))
        state = status.get('wpa_state', '')
        if state != 'COMPLETED':
            return dict(state='looking' if state not in ('INACTIVE', 'DISCONNECTED', 'INTERFACE_DISABLED') else 'off')
        signal = fields(supplicant.ask('SIGNAL_POLL')).get('RSSI')
        key = status.get('key_mgmt', '')
        return dict(state='connected', id=unescape(status['ssid']).hex(), name=shown(unescape(status['ssid'])), band=band(int(status['freq'])),
                    signal_dbm=int(signal) if signal else None,
                    protection='WPA3' if 'SAE' in key else 'Encrypted' if 'OWE' in key else 'WPA2' if 'PSK' in key else '')


def status(ingress):
    management = wc_management.interfaces()
    addresses = _addresses()
    here = arrived(ingress, addresses, management)
    connections, seen = [], set()
    for interface, address, up in sorted(addresses, key=lambda entry: ':' in entry[1]):
        kind_ = way(interface, management)
        if up and kind_ in ('wifi', 'usb', 'ethernet', 'bluetooth', 'tailscale') and interface not in seen:
            seen.add(interface)
            connections.append(dict(kind=kind_, address=address))
    host = socket.gethostname()
    result = dict(supported=supported(), arrived=here, connections=connections, address=f'https://{host}.local/',
                  country=country(), radio=False, saved=None, link=None, change=None, jobs=[])
    if not result['supported']:
        return result
    try:
        # A capture that the app runs over this network ends with it, although it uses another radio.
        result.update(jobs=sorted({lease['owner'] for lease in wc_resources.call(dict(op='status')) if lease.get('job') != 'wifi-change'}))
    except (OSError, ValueError):
        pass
    saved = wc_management.saved()
    result.update(saved=dict(name=shown(saved[0]), password=saved[1]) if saved else None, change=change())
    if result['change']:
        # Only the owner's own way in proves something. A browser on the cable or the sensor's screen always
        # reaches it: that is proof enough when the change was made there, and not for an owner elsewhere.
        cable = here in OTHER_WAYS
        ask = cable and (result['change']['from'] not in OTHER_WAYS or result['change']['internet'] == 'sign-in')
        result['change'].update(confirm='ask' if ask else 'auto')
    try:
        result.update(link=link(sorted(management)[0]), radio=True)
    except (OSError, IndexError, KeyError, ValueError):
        pass
    return result


# --- What the page asks for -----------------------------------------------------------------------------------

def join(ingress, network=None, name=None, password=None):
    interface, phy = radio()
    password = password or None
    if network:
        raw = bytes.fromhex(network)
        wc_management.check('-', password)
    elif name:
        raw = name.encode()
        wc_management.check(name, password)
    else:
        raise ValueError('Choose a network from the list, or type its name.')
    _supplicant(interface).close()
    with _join:
        if (change() or {}).get('under_way'):
            raise wc_resources.BusyError('The sensor is changing its Wi-Fi network. Wait until that is finished.')
        saved = wc_management.saved()
        lease = wc_resources.call(dict(op='acquire', resources=[phy], owner='Wi-Fi network change', job='wifi-change'))
        try:
            state = dict(id=secrets.token_hex(16), state='starting', started=time.monotonic(), name=shown(raw), raw=raw.hex(),
                         previous=shown(saved[0]) if saved else None, **{'from': arrived(ingress)})
            _file('answer.json').unlink(missing_ok=True)
            _write('trial.conf', wc_management.supplicant(raw, password))
            _write('request.json', dict(token=lease['token'], interface=interface))
            _write('change.json', state)
            subprocess.run(['systemctl', 'start', UNIT], check=True, capture_output=True, timeout=15)
        except BaseException:
            for file in ('trial.conf', 'request.json', 'change.json'):
                _file(file).unlink(missing_ok=True)
            wc_resources.call(dict(op='release', token=lease['token']))
            raise
    return status(ingress)


def answer(identifier, action, ingress):
    """`keep` the new network, or go `back` to the old one now."""
    state = change()
    if not state or state['id'] != identifier or not state['under_way'] or (action == 'keep' and state['state'] != 'joined'):
        raise wc_resources.BusyError('This change of network is over. Look at what the page says now.')
    _write('answer.json', dict(id=identifier, action=action))
    deadline = time.monotonic() + ANSWER_SECONDS
    while time.monotonic() < deadline and (change() or {}).get('state') == state['state']:
        time.sleep(.1)
    return status(ingress)


def forget(ingress):
    interface, _ = radio()
    if arrived(ingress) not in OTHER_WAYS:
        raise ValueError('You are using this network now, so forgetting it would cut you off. '
                         'Join another network instead, or connect the USB cable and forget it from there.')
    if (change() or {}).get('under_way'):
        raise wc_resources.BusyError('The sensor is changing its Wi-Fi network. Wait until that is finished.')
    wc_management.forget()
    wc_management.select()
    _file('change.json').unlink(missing_ok=True)
    reload()
    return status(ingress)


# --- wc-wifi-change.service -----------------------------------------------------------------------------------

def internet(interface, run=subprocess.run):
    """yes, no, or sign-in: what a request to our own address gets on this network. Nothing about the sensor is sent."""
    try:
        if re.search(r'^CAPTIVE_PORTAL=.', (LEASES / socket_index(interface)).read_text(), re.M):
            return 'sign-in'
    except OSError:
        pass
    try:
        found = run(['resolvectl', '-4', '--legend=no', '--interface=' + interface, 'query', INTERNET_HOST],
                    check=True, capture_output=True, text=True, timeout=6).stdout
        with socket.socket() as web:
            web.settimeout(5)
            # Through this radio, also on a board where Ethernet is the better way out.
            web.setsockopt(socket.SOL_SOCKET, 25, interface.encode() + b'\0')     # SO_BINDTODEVICE
            web.connect((re.search(r'\d+\.\d+\.\d+\.\d+', found)[0], 80))
            web.sendall(f'HEAD / HTTP/1.1\r\nHost: {INTERNET_HOST}\r\nConnection: close\r\n\r\n'.encode())
            reply = web.recv(4096).decode('latin-1')
    except (OSError, TypeError, subprocess.SubprocessError):
        return 'no'
    return 'yes' if re.search(rf'^location:\s*https://(www\.)?{re.escape(INTERNET_HOST)}/', reply, re.I | re.M) else 'sign-in'


def socket_index(interface):
    return str(socket.if_nametoindex(interface))


class Trial:
    def __init__(self, interface, state):
        self.interface, self.state, self.raw = interface, state, bytes.fromhex(state['raw'])
        self.supplicant = None

    def say(self, name, **more):
        self.state.update(more, state=name)
        _write('change.json', self.state)
        print('wc-wifi-change:', name, more.get('reason') or '', flush=True)

    def over(self, end):
        """The console hears of it from `restore`, when this change has left nothing that the next one could meet."""
        self.state['end'] = end
        _write('change.json', self.state)
        print('wc-wifi-change:', end, flush=True)

    def wants(self):
        reply = _read('answer.json')
        return reply.get('action') if reply and reply.get('id') == self.state['id'] else None

    def status(self):
        """wpa_supplicant's own state. It may have been restarted by systemd: then talk to the new one."""
        try:
            if self.supplicant is None:
                self.supplicant = Supplicant(self.interface, 'change-')
                self.supplicant.ask('ATTACH')
            return fields(self.supplicant.ask('STATUS'))
        except OSError:
            self.close()
            return {}

    def close(self):
        if self.supplicant is not None:
            self.supplicant.close()
        self.supplicant = None

    def on(self, raw):
        status = self.status()
        return status.get('wpa_state') == 'COMPLETED' and unescape(status.get('ssid', '')) == raw

    def why_not(self, wrong, likely, refused, tried):
        """No connection in time: the most useful reason the radio gave."""
        if wrong:
            return 'password'
        try:
            kinds = {kind(station['flags']) for station in stations(self.supplicant) if station['name'] == self.raw}
        except (AttributeError, OSError, KeyError, ValueError):
            kinds = set()
        _name, password = wc_management.saved(_file('trial.conf'))
        if kinds and not kinds & ({'password'} if password else {'open'}):
            return 'enterprise' if 'enterprise' in kinds else 'old' if 'old' in kinds else 'no-password' if 'open' in kinds else 'needs-password'
        if likely:
            return 'likely-password'
        return 'refused' if refused or tried else 'not-found'

    def joined(self):
        """Join the new network; None, or the reason why not."""
        deadline = time.monotonic() + JOIN_SECONDS
        wrong = likely = refused = 0
        tried = False
        while time.monotonic() < deadline:
            if self.wants() == 'back':
                return 'cancelled'
            if self.on(self.raw):
                return None
            if self.supplicant is None:
                time.sleep(.5)
                continue
            for event in self.supplicant.listen(1):
                tried = tried or 'Trying to' in event
                # WPA3 says it in a refusal of its own (15), or in a general one (1); WPA2 by giving up for a while.
                if 'reason=WRONG_KEY' in event or re.match(r'CTRL-EVENT-AUTH-REJECT .*\bauth_type=3\b.*\bstatus_code=15\b', event):
                    wrong += 1
                elif re.match(r'CTRL-EVENT-AUTH-REJECT .*\bauth_type=3\b.*\bstatus_code=1\b', event):
                    likely += 1
                elif re.match(r'CTRL-EVENT-(AUTH|ASSOC)-REJECT', event):
                    refused += 1
            # Not at the first: a weak signal can look like a wrong password once.
            if wrong + likely >= 2 or refused >= 4:
                break
        return self.why_not(wrong, likely, refused, tried)

    def lease(self):
        try:
            found = (LEASES / socket_index(self.interface)).stat()
            return found.st_ino, found.st_mtime_ns
        except OSError:
            return None

    def address(self, before):
        """The address the new network gave: one from before the change does not count."""
        subprocess.run(['networkctl', 'reconfigure', self.interface], capture_output=True, timeout=10)
        deadline = time.monotonic() + ADDRESS_SECONDS
        while time.monotonic() < deadline and self.wants() != 'back':
            mine = [address for interface, address, _ in _addresses() if interface == self.interface]
            fourth = [address for address in mine if ':' not in address]
            if fourth and self.lease() not in (None, before):
                return fourth[0]
            # A network with IPv6 only: the address arrives without a lease, after the old ones are gone.
            if mine and not fourth and deadline - time.monotonic() < ADDRESS_SECONDS / 2:
                return mine[0]
            time.sleep(.5)
        return None

    def attempt(self):
        """None once the new network is saved, or the reason to go back."""
        time.sleep(SWITCH_AFTER)
        before = self.lease()
        self.status()
        self.say('joining')
        wc_management.select(_file('trial.conf'))
        reload()
        if self.supplicant is not None:
            self.supplicant.heard.clear()
        reason = self.joined()
        if reason:
            return reason
        self.say('address')
        address = self.address(before)
        if not address:
            return 'cancelled' if self.wants() == 'back' else 'no-address'
        self.say('joined', address=address, internet=internet(self.interface), deadline=time.monotonic() + CONFIRM_SECONDS)
        seen = time.monotonic()
        while True:
            wish = self.wants()
            if wish == 'keep':
                wc_management.save(_file('trial.conf').read_text(encoding='utf-8'))
                wc_management.select()
                self.over('kept')
                return None
            if wish == 'back':
                return 'cancelled'
            now = time.monotonic()
            if self.on(self.raw):
                seen = now
            if now - seen > LOST_SECONDS:
                return 'lost'
            if now > self.state['deadline']:
                return 'not-confirmed'
            time.sleep(.5)

    def back(self, reason):
        self.say('returning', reason=reason, deadline=None, address=None)
        if reason == 'cancelled':
            # The browser may have asked over the network being left: let its answer go out first.
            time.sleep(SWITCH_AFTER)
        wc_management.select()
        reload()
        saved = wc_management.saved()
        deadline = time.monotonic() + RETURN_SECONDS
        while saved and time.monotonic() < deadline and not (
                self.on(saved[0]) and any(interface == self.interface for interface, *_ in _addresses())):
            time.sleep(.5)
        self.over('returned')


def run():
    request, state = _read('request.json'), _read('change.json')
    _file('request.json').unlink(missing_ok=True)
    if not request or not state:
        raise SystemExit('no change was asked for')
    with wc_resources.attached(request['token']):
        trial = Trial(request['interface'], state)
        try:
            reason = trial.attempt()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print('wc-wifi-change:', type(error).__name__, file=sys.stderr)
            reason = 'stopped'
        if reason:
            trial.back(reason)
        trial.close()


def restore():
    """After the service ended, however it ended: nothing of an unconfirmed network is left."""
    trial = _file('trial.conf')
    if wc_management.ACTIVE.exists() and wc_management.ACTIVE.resolve() == trial.resolve():
        wc_management.select()
        try:
            reload()
        except (OSError, subprocess.SubprocessError) as error:
            # A driver that hangs. The saved network is chosen, and the rest has to happen all the same.
            print('wc-wifi-change: the old network could not be joined again:', type(error).__name__, file=sys.stderr)
    for path in (_file('trial.conf'), _file('request.json'), _file('answer.json'), *wc_management.RUNTIME.glob('change-*')):
        path.unlink(missing_ok=True)
    state = _read('change.json')
    if state and state['state'] in UNDER_WAY:
        end = state.pop('end', None)
        state.update(dict(state=end) if end else dict(state='returned', reason='stopped', address=None), deadline=None, ended=time.monotonic())
        _write('change.json', state)


if __name__ == '__main__':
    if os.geteuid() != 0 or sys.argv[1:] not in (['run'], ['restore']):
        sys.exit('This is wc-wifi-change.service: change the network in the console.')
    run() if sys.argv[1] == 'run' else restore()

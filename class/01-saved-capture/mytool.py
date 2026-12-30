#!/usr/bin/env python3
"""Which Wi-Fi networks are in this capture, how strong, and on which channel?

    python3 mytool.py clinic.pcap          a table
    python3 mytool.py clinic.pcap --json   the same as JSON, for another program

It only reads a file. It uses tshark, which is on the sensor and comes with Wireshark.
"""
import argparse
import json
import shutil
import subprocess
import sys

FIELDS = ('wlan.bssid', 'wlan.ssid', 'radiotap.channel.freq', 'radiotap.dbm_antsignal', 'wlan.rsn.akms.type',
          'wlan.wfa.ie.wpa.akms', 'wlan.fixed.capabilities.privacy')
BEACON = 'wlan.fc.type_subtype == 0x0008'        # beacons only: not probe requests, not probe responses
SECURITY = {'1': 'WPA2-Enterprise', '2': 'WPA2', '6': 'WPA2', '8': 'WPA3', '18': 'OWE'}


def security(rsn, wpa, privacy):
    """WPA2 and newer say so in one part of the beacon, the first WPA in another. WEP only sets the "privacy" bit."""
    if rsn:
        return SECURITY.get(rsn, 'type ' + rsn)
    if wpa:
        return 'WPA-Enterprise' if int(wpa, 0) & 0xff == 1 else 'WPA'          # the maker's number, then the kind
    return 'WEP' if privacy in ('1', 'True') else 'open'         # tshark writes 1 or True, depending on its version


def channel(mhz):
    if mhz == 2484:
        return 14
    if mhz < 2484:
        return (mhz - 2407) // 5
    return (mhz - 5000) // 5 if mhz < 5950 else (mhz - 5950) // 5


def name_of(text):
    """tshark prints a network's name as hexadecimal numbers. Make it readable again."""
    if text in ('', '<MISSING>'):
        return '(hidden)'
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return text
    if not raw.strip(b'\0'):
        return '(hidden)'
    # A name can hold anything, also characters that would confuse a terminal or a web page.
    return ''.join(c if c.isprintable() else '?' for c in raw.decode('utf-8', 'replace'))


def read(capture):
    tshark = shutil.which('tshark') or sys.exit('tshark is missing. On the sensor it is there; on a laptop install Wireshark.')
    command = [tshark, '-r', capture, '-Y', BEACON, '-T', 'fields', '-E', 'separator=/t', '-E', 'occurrence=f']
    for field in FIELDS:
        command += ['-e', field]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        sys.exit('tshark could not read it: ' + done.stderr.strip()[-300:])
    return table(done.stdout)


def table(text):
    found = {}
    for line in text.splitlines():
        bssid, ssid, mhz, dbm, rsn, wpa, privacy = (line.split('\t') + [''] * 7)[:7]
        row = found.setdefault(bssid, {'name': name_of(ssid), 'address': bssid, 'beacons': 0, 'signals': [], 'channel': None,
                                       'security': security(rsn, wpa, privacy)})
        row['beacons'] += 1
        if mhz:
            row['channel'] = channel(int(mhz))
        if dbm:
            row['signals'].append(int(dbm))
    rows = []
    for row in found.values():
        signals = sorted(row.pop('signals'))
        row['dbm'] = signals[len(signals) // 2] if signals else None        # the middle one, not the best one
        rows.append(row)
    return sorted(rows, key=lambda row: -999 if row['dbm'] is None else row['dbm'], reverse=True)


def show(rows):
    print(f'{"NAME":24} {"ADDRESS":18} {"CH":>3} {"dBm":>4} {"BEACONS":>7}  SECURITY')
    for row in rows:
        dbm = '-' if row['dbm'] is None else row['dbm']
        print(f'{row["name"][:24]:24} {row["address"]:18} {row["channel"] or "-":>3} {dbm:>4} {row["beacons"]:>7}  {row["security"]}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('capture')
    parser.add_argument('--json', action='store_true')
    options = parser.parse_args()
    result = read(options.capture)
    print(json.dumps(result, indent=1)) if options.json else show(result)

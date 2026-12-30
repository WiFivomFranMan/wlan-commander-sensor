"""Read-only lab diagnostics and broker-owned scan-to-select support."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def command(args):
    with tempfile.TemporaryFile() as output:
        result=subprocess.run(args,stdout=output,stderr=subprocess.DEVNULL,timeout=10)
        output.seek(0)
        return {'exit_code':result.returncode,'output':output.read(131072).decode(errors='replace')}


def inspect(section):
    commands={
        'processes':['ps','-eo','pid,comm,pcpu,pmem,rss','--sort=-pcpu'],
        'processes-memory':['ps','-eo','pid,comm,pcpu,pmem,rss','--sort=-rss'],
        'addresses':['ip','-j','address','show'],
        'routes':['ip','-j','route','show','table','all'],
        'neighbors':['ip','-j','neigh','show'],
        'firewall':['nft','list','ruleset'],
        'dmesg':['dmesg','--level=emerg,alert,crit,err,warn,notice,info,debug','--color=never'],
        'interfaces':['iw','phy'],
        'packages':['dpkg-query','-W','-f=${Package}\t${Version}\n']}
    if section=='users':
        return {'users':Path('/etc/passwd').read_text(),'groups':Path('/etc/group').read_text()}
    if section=='dns':
        return {'resolver':Path('/etc/resolv.conf').read_text()}
    if section=='licenses':
        root=Path('/usr/share/doc/wc-radius-toolkit')
        return {'license':(root/'LICENSE').read_text(),'upstream':json.loads((root/'UPSTREAM.json').read_text()),
                'native':json.loads((root/'native-build.json').read_text()),'source_archive':'/usr/share/doc/wc-radius-toolkit/source.tar.gz'}
    if section not in commands:
        raise ValueError('Unknown diagnostic section')
    return command(commands[section])


def scan(interface):
    import wc_radius_jobs, wc_capture, wc_capabilities, wc_resources, wc_scan
    wc_radius_jobs._interface(interface)
    radio=next((r for r in wc_capabilities.radio_inventory() if interface in r['interfaces'] and r['verified']),None)
    if radio is None:
        raise ValueError('Choose a verified Wi-Fi interface')
    wc_capture.preflight(interface)
    lease=wc_resources.call({'op':'acquire','resources':[radio['resource']],'owner':'RADIUS SSID scan','job':'radius-scan'})
    try:
        wc_resources.call({'op':'attach','token':lease['token']})
        text=wc_scan.scan(interface);rows=[]
        for block in re.split(r'(?m)^BSS ',text)[1:]:
            ssid=re.search(r'(?m)^\s*SSID: (.*)$',block)
            frequency=re.search(r'(?m)^\s*freq: (\d+)',block)
            signal=re.search(r'(?m)^\s*signal: ([-\d.]+)',block)
            if ssid:
                rows.append({'bssid':block.split('(')[0].strip(),'ssid':ssid.group(1),
                             'mhz':int(frequency.group(1)) if frequency else None,
                             'dbm':float(signal.group(1)) if signal else None})
        return {'networks':rows[:1000]}
    finally:
        wc_resources.call({'op':'finish','token':lease['token']})

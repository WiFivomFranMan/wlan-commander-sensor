#!/usr/bin/python3
"""Correct unprogrammed Pi UART controller addresses before BlueZ reads bonds."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

TEMPLATES = {'AA:AA:AA:AA:AA:AA', '43:45:C0:00:1F:AC'}
PI_UART_BOARDS = ('raspberry-pi-4', 'raspberry-pi-5', 'raspberry-pi-cm4', 'wlanpi-pro', 'wlanpi-go')
DISABLED = Path('/data/settings/bluetooth-disabled')


def address_for(machine_id):
    if not re.fullmatch(r'[0-9a-f]{32}', machine_id):
        raise ValueError('Invalid persistent machine identity')
    digest=hashlib.sha256(('wc-bluetooth:'+machine_id).encode()).hexdigest()[:10]
    return ('02:'+':'.join(digest[i:i+2] for i in range(0,10,2))).upper()


def replacement(board, driver, current, machine_id, paired_infos):
    if board not in PI_UART_BOARDS or driver!='hci_uart_bcm' or current not in TEMPLATES:
        return None
    if paired_infos:
        raise ValueError('Bluetooth template address has existing device records; explicit bond migration required')
    return address_for(machine_id)


def run(*args):
    # BlueZ needs a pollable stdin that remains open until its async reply.
    # /dev/null cannot be polled; closing a pipe early can discard its output.
    reader, writer = os.pipe()
    try:
        return subprocess.check_output(['/usr/bin/btmgmt',*args],text=True,timeout=8,stdin=reader,stderr=subprocess.PIPE)
    finally:
        os.close(reader)
        os.close(writer)


def read_address(adapter, expected=None):
    deadline=time.monotonic()+8
    while True:
        info=run('--index',adapter,'info')
        match=re.search(r'\baddr ([0-9A-Fa-f:]{17})\b',info)
        current=match[1].upper() if match else None
        if current and (expected is None or current==expected):return current
        if time.monotonic()>=deadline:raise ValueError('Bluetooth controller address unavailable or readback mismatch')
        time.sleep(.1)


def main():
    assert os.geteuid()==0
    if DISABLED.exists():
        return
    board=Path('/run/wc-board/board').read_text().strip()
    if board not in PI_UART_BOARDS:
        return
    machine_id=Path('/data/identity/machine-id').read_text().strip()
    records=[]
    for device in sorted(Path('/sys/class/bluetooth').glob('hci*')):
        if not re.fullmatch(r'hci\d+',device.name):continue
        driver=(device/'device/driver').resolve().name
        if driver!='hci_uart_bcm':continue
        current=read_address(device.name)
        paired=list((Path('/data/settings/bluetooth')/current).glob('*/info'))
        target=replacement(board,driver,current,machine_id,paired)
        if target:
            # The management API uses the kernel's supported address callback.
            # Never send raw vendor HCI commands or change USB adapters.
            # During the kernel's two-second automatic power-off window,
            # management reports "off" while the UART is physically up.
            # Close it first so Set Public Address performs reconfiguration
            # instead of leaving the controller hidden in HCI_CONFIG.
            subprocess.run(['/usr/bin/hciconfig',device.name,'down'],check=True,timeout=8,
                           stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            run('--index',device.name,'public-addr',target)
            # Set Public Address queues asynchronous kernel reconfiguration;
            # wait for it before allowing BlueZ to load persistent bonds.
            read_address(device.name,target)
        records.append(dict(adapter=device.name,before=current,address=target or current,changed=bool(target)))
    Path('/run/wc-board/bluetooth-identity.json').write_text(json.dumps(records,indent=2)+'\n')


if __name__=='__main__':main()

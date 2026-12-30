#!/usr/bin/env python3
"""Listen on one channel for a moment, then print the same table as mytool.py. It never sends anything.

    sudo python3 live.py 5180              20 seconds on 5180 MHz (channel 36)
    sudo python3 live.py 2437 --seconds 5  5 seconds on channel 6

One radio, one job. The sensor keeps a list of who uses which radio. This program asks for the radio first,
and stops with "busy" when the app or a scan has it. Afterwards it gives the radio back.
Just after a start or a new card the sensor checks the radio itself: then wait ten seconds and try again.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '01-saved-capture'))
sys.dont_write_bytecode = True                   # this runs as root: leave no files of root's in your folder
import mytool

RADIO = 'mon0'


def run(*command, check=True):
    done = subprocess.run(command, capture_output=True, text=True)
    if check and done.returncode:
        sys.exit(f'{" ".join(command[:3])}: {(done.stderr or done.stdout).strip()[-300:]}')
    return done


def managed_partner():
    """The normal Wi-Fi interface on the same radio. While it is up, the channel can't be changed."""
    phy = os.path.basename(os.path.realpath(f'/sys/class/net/{RADIO}/phy80211'))
    for net in Path('/sys/class/net').iterdir():
        if net.name != RADIO and (net / 'phy80211').exists() and os.path.basename(os.path.realpath(net / 'phy80211')) == phy:
            if 'type managed' in run('iw', 'dev', net.name, 'info').stdout:
                return net.name
    return None


def is_up(name):
    return bool(int(Path(f'/sys/class/net/{name}/flags').read_text(), 16) & 1)


def listen(mhz, seconds, target):
    """Runs while this program holds the radio."""
    partner = managed_partner()
    was_up = bool(partner) and is_up(partner)
    if was_up and 'Connected to' in run('iw', 'dev', partner, 'link').stdout:
        sys.exit(f'{partner} is connected to a network. Disconnect it first, or use another radio.')
    try:
        if was_up:
            run('ip', 'link', 'set', partner, 'down')
        run('ip', 'link', 'set', RADIO, 'up')
        run('iw', 'dev', RADIO, 'set', 'freq', str(mhz))
        Path(target).unlink(missing_ok=True)             # the recording of last time
        # -Z root: write as the user who started it. -s 512: enough for a beacon, too short to keep what people send.
        recorder = subprocess.Popen(['tcpdump', '-Z', 'root', '-i', RADIO, '-s', '512', '-w', str(target), 'type mgt subtype beacon'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        time.sleep(seconds)
        recorder.terminate()
        note = recorder.communicate(timeout=10)[1]
        if recorder.returncode not in (0, -15):
            sys.exit('tcpdump: ' + note.strip()[-300:])
    finally:
        if was_up:
            run('ip', 'link', 'set', partner, 'up', check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mhz', type=int)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--save', default='/tmp/mytool-live.pcap')
    parser.add_argument('--holding', action='store_true', help=argparse.SUPPRESS)
    options = parser.parse_args()
    if os.geteuid():
        sys.exit('Run it with sudo: a radio needs that.')
    if not Path(f'/sys/class/net/{RADIO}').exists():
        sys.exit(f'{RADIO} is not there. Is a Wi-Fi card fitted? Try: sudo wc-monitor create')
    if not 1 <= options.seconds <= 300:
        sys.exit('Choose 1 to 300 seconds.')
    if not options.holding:
        # wc-tools takes the radio for us, then starts this file again. It is free again when that ends.
        os.execvp('wc-tools', ['wc-tools', 'run', '--interface', RADIO, '--owner', 'My tool', '--', sys.executable,
                               str(Path(__file__).resolve()), str(options.mhz), '--seconds', str(options.seconds),
                               '--save', options.save, '--holding'])
    print(f'Listening on {options.mhz} MHz for {options.seconds} seconds ...', flush=True)
    listen(options.mhz, options.seconds, options.save)
    rows = mytool.read(options.save)
    mytool.show(rows)
    if not rows:
        print('Nothing heard. Is there a network on this channel?')


if __name__ == '__main__':
    main()

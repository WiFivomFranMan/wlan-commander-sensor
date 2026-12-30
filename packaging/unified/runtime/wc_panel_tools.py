"""FPMS adapter for the same managed tool backend used by the API."""
import configparser
from pathlib import Path

import wc_capabilities
import wc_jobs
import wc_resources


def running(tool):
    return any(job.get('job') == tool for job in wc_resources.call(dict(op='status')))


def start(tool):
    if tool == 'profiler':
        config = configparser.ConfigParser()
        config.read('/etc/wlanpi-profiler/config.ini')
        section = config['GENERAL']
        interface = section.get('interface', 'wlan0')
        channel = section.getint('channel', 36)
        frequency = 2484 if channel == 14 else 2407 + 5 * channel if channel <= 13 else 5000 + 5 * channel
        return wc_jobs.start(tool, interface, frequency)
    if tool not in ('kismet', 'scanner'):
        raise ValueError('unsupported panel tool')
    inventory = wc_capabilities.capabilities()
    entry = next(t for t in inventory['tools'] if t['id'] == tool)
    if not entry['available']:
        owners = [owner for busy in entry['busy'] for owner in busy['owners']]
        raise ValueError(('Busy: ' + ', '.join(owners) + '; stop that job first') if owners else entry['reason'])
    radio = next(r for r in inventory['radios'] if r['resource'] in entry['free_radios'] and r['interfaces'])
    return wc_jobs.start(tool, radio['interfaces'][0])


def stop(tool):
    return wc_jobs.stop(tool)


def clean_profiler(files=False):
    import subprocess
    command = ['/usr/local/sbin/wc-tools', 'run', '--resource', 'tool-profiler',
               '--owner', 'Profiler cleanup', '--', '/opt/wlanpi-profiler/bin/profiler',
               '--files_path', '/data/tools/profiler/reports', '--clean', '--yes']
    if files:
        command.append('--files')
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'Profiler cleanup failed')


def scan(interface):
    import subprocess
    command = ['/usr/local/sbin/wc-tools', 'run', '--interface', interface, '--owner', 'Scanner',
               '--', '/usr/bin/python3', '/usr/local/lib/wc-unified/wc_scan.py', interface]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'Scan failed')
    return result.stdout


def scan_interface():
    inventory = wc_capabilities.capabilities()
    entry = next(t for t in inventory['tools'] if t['id'] == 'scanner')
    resources = entry['free_radios'] or entry['radios']
    for resource in resources:
        radio = next(r for r in inventory['radios'] if r['resource'] == resource)
        if radio['interfaces']:
            return radio['interfaces'][0]
    raise ValueError('No connected radio supports scanning')

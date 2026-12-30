"""Preserve legacy Profiler API shapes while routing operations through leases."""
import asyncio
import configparser
import json
from pathlib import Path
import subprocess

from wlanpi_core.models.validation_error import ValidationError
import wc_jobs
import wc_resources


def invoke(function, *args):
    try:
        return function(*args)
    except wc_resources.BusyError as error:
        raise ValidationError(str(error), 409) from error
    except ValueError as error:
        raise ValidationError(str(error), 400) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise ValidationError('Profiler runtime unavailable; inspect the device journal', 503) from error


def configured():
    config = configparser.ConfigParser()
    config.read('/etc/wlanpi-profiler/config.ini')
    return config['GENERAL']


async def start_profiler(args):
    values = args.model_dump(exclude_none=True)
    settings = configured()
    interface = values.pop('interface', None) or settings.get('interface', 'wlan0')
    frequency = values.pop('frequency', None)
    channel = values.pop('channel', None) or settings.getint('channel', 36)
    if frequency is None:
        frequency = 2484 if channel == 14 else 2407 + 5 * channel if channel <= 13 else 5000 + 5 * channel
    if values.pop('wpa3_personal', False):
        raise ValidationError('This Profiler version supports WPA3 transition mode, not WPA3-only mode', 400)
    await asyncio.to_thread(invoke, wc_jobs.start, 'profiler', interface, frequency, values)
    return True


def stop_profiler():
    invoke(wc_jobs.stop, 'profiler')
    return True


def get_status():
    jobs = invoke(wc_resources.call, dict(op='status'))
    active = any(j.get('job') == 'profiler' for j in jobs)
    info = {}
    if active:
        try:
            info = json.loads(Path('/run/wlanpi-profiler.info.json').read_text())
        except (OSError, ValueError):
            pass
    ssid_path = Path('/run/wlanpi-profiler.ssid')
    ssid = ssid_path.read_text().strip() if active and ssid_path.exists() else None
    return dict(running=active and ssid is not None, ssid=ssid,
                passphrase=info.get('passphrase') or configured().get('passphrase', ''))

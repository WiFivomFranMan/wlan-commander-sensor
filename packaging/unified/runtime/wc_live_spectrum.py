"""One bounded shared spectrum session; HTTP observers never spawn extra FFT readers."""
import asyncio
import json
import math
import re
import time
import sys
from pathlib import Path
import uuid

import wc_results
import wc_c5
import wc_usb_spectrum
import wc_wcn7850_spectrum

process = None
reader = None
latest = None
failure = None
run_id = None
control = asyncio.Lock()
source_name = 'wcn7850'
band_name = '5'
selected_boards = []
release_confirmed = False


async def terminate(child):
    """Bound shutdown even when a helper fails to honor SIGTERM."""
    if child.returncode is not None:
        return False
    child.terminate()
    try:
        await asyncio.wait_for(child.wait(), 15)
        return False
    except TimeoutError:
        child.kill()
        await asyncio.wait_for(child.wait(), 5)
        return True


def status():
    return {'active': process is not None and process.returncode is None,
            'frame': latest, 'error': failure, 'run_id': run_id,
            'relative_uncalibrated': source_name in ('wcn7850', 'esp_sdr'), 'source': source_name, 'band': band_name, 'max_sample_hz': 10, 'boards': selected_boards, 'idle_restored': release_confirmed if source_name == 'esp_sdr' else None}


async def start(band, source='wcn7850', boards=None):
    global process, reader, latest, failure, run_id, source_name, band_name, selected_boards, release_confirmed
    if source not in ('wcn7850', 'wipry', 'nxt2000', 'esp_sdr') or band not in ('2', '5', '6') or (source == 'wcn7850' and band == '2') or (source == 'esp_sdr' and band == '6'):
        raise ValueError('Select a supported analyzer and band')
    if source != 'esp_sdr' and boards is not None:
        raise ValueError('C5 boards apply only to ESP-SDR')
    async with control:
        if status()['active']:
            raise ValueError('A spectrum session is already running')
        if reader and not reader.done():
            await asyncio.shield(reader)
        selected = []
        if source == 'esp_sdr':
            inventory = await asyncio.to_thread(wc_c5.inventory)
            idle = [b['serial'] for b in inventory['boards'] if b['compatible'] and not b['busy']]
            selected = [wc_c5.board_id(b) for b in boards] if boards is not None else idle[:6]
            if not 1 <= len(selected) <= 6 or len(set(selected)) != len(selected) or not set(selected).issubset(idle):
                raise ValueError('Select one to six idle C5 spectrum boards')
        elif source == 'wcn7850':
            await asyncio.to_thread(wc_wcn7850_spectrum.radio_preflight)
        elif len(wc_usb_spectrum.devices(source)) != 1:
            raise ValueError(f"Connect exactly one {'WiPry Clarity' if source == 'wipry' else 'NetAlly NXT-2000'} over USB.")
        source_name, band_name = source, band
        selected_boards = selected
        latest, failure = None, None
        release_confirmed = False
        run_id = wc_results.create('spectrum', {'source': source, 'band': band,
                                               'relative_uncalibrated': source in ('wcn7850', 'esp_sdr'), 'boards': selected}, 'running')['id']
        try:
            command = ['/usr/local/sbin/wc-wcn7850-spectrum', 'stream', '--band', band, '--sweep'] if source == 'wcn7850' else ['/usr/local/sbin/wc-usb-spectrum', '--source', source, '--band', band]
            if source == 'esp_sdr':
                command = [sys.executable, str(Path(__file__).with_name('wc_c5_worker.py')), 'spectrum', '--band', band, '--session-id', uuid.uuid4().hex]
                for serial in selected:
                    command += ['--board', serial]
            process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE,
                      stderr=asyncio.subprocess.PIPE, limit=1048576)
        except BaseException:
            wc_results.finish(run_id, 'failed')
            raise
        child, identifier = process, run_id
        ready = asyncio.Event()
        sweep = wc_wcn7850_spectrum.BandSweep(band) if source == 'wcn7850' else None
        async def consume():
            global latest, failure, release_confirmed
            async def errors():
                global failure, release_confirmed
                while line := await child.stderr.readline():
                    text = line.decode(errors='replace').strip()
                    if source == 'esp_sdr':
                        try:
                            event = json.loads(text)
                            if event.get('type') == 'released':
                                release_confirmed = event.get('boards') == min(len(selected), len(wc_c5.sdr.tile_centers('24' if band == '2' else '5')))
                                continue
                        except ValueError:
                            pass
                    if text and not text.startswith(('Traceback ', 'File "', '^', '~')):    # the last line of a crash is its reason
                        failure = re.sub(r'^[\w.]*(?:Error|Exception|Interrupt): ', '', text)[:512]
            stderr = asyncio.create_task(errors())
            try:
                while line := await child.stdout.readline():
                    if source != 'esp_sdr' and line.strip() == b'WLC_SPECTRAL_READY':
                        ready.set()
                        continue
                    value = json.loads(line)
                    if source == 'esp_sdr':
                        if value.get('type') == 'started':
                            continue
                        wc_c5.validate_frame(value, band, selected)
                        bins = value.get('samples')
                        expected = (83, 2400.5, 1.) if band == '2' else (375, 5150.+745./750., 745./375.)
                        if (value.get('type') != 'frame' or value.get('source') != 'esp_sdr'
                            or value.get('complete') is not True or value.get('missing_bins') != []
                            or value.get('units') != 'relative_encoded_fft' or value.get('calibrated') is not False
                            or value.get('snapshot_gaps') is not True or not isinstance(bins, list) or len(bins) != expected[0]
                            or value.get('bins') != expected[0] or value.get('band') != (0 if band == '2' else 1)
                            or type(value.get('board_count')) is not int or not 1 <= value['board_count'] <= len(selected)
                            or any(type(v) is not int or not 0 <= v <= 255 for v in bins)):
                            raise ValueError('Incomplete or invalid C5 spectral frame')
                        for key, wanted in zip(('start_mhz', 'step_mhz'), expected[1:]):
                            if type(value.get(key)) not in (int, float) or not math.isclose(value[key], wanted, rel_tol=1e-9, abs_tol=1e-9):
                                raise ValueError('Invalid C5 frequency geometry')
                        previous = (latest or {}).get('timestamp_ms')
                        timestamp = value.get('timestamp_ms')
                        if type(timestamp) is not int or timestamp <= 0 or (previous is not None and timestamp <= previous):
                            raise ValueError('C5 timestamps did not advance')
                        value['frame_hz'] = 1000./(timestamp-previous) if previous is not None else 0
                    elif source == 'wcn7850':
                        value = sweep.accept(value)
                        if value is None:
                            continue
                    else:
                        bins = value.get('samples')
                        if value.get('source') != source or value.get('units') != 'dBm' or not isinstance(bins, list) or not 1 <= len(bins) <= 65536 or not any(v is not None for v in bins) or any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in bins):
                            raise ValueError('Invalid USB spectral frame')
                        for key in ('start_mhz', 'step_mhz'):
                            if type(value.get(key)) not in (int, float) or not math.isfinite(value[key]) or value[key] <= 0:
                                raise ValueError('Invalid USB frequency geometry')
                    latest = {**value, 'sequence': (latest or {}).get('sequence', 0) + 1,
                              'received_at': time.time()}
                    ready.set()
                await child.wait()
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                failure = str(error)[:512]
                if source == 'esp_sdr':
                    latest = None
                if await terminate(child):
                    failure += ' The analyzer had to be stopped.'
            finally:
                await stderr
                if source == 'esp_sdr' and not release_confirmed:
                    failure = failure or 'C5 idle restoration is not confirmed'
                wc_results.finish(identifier, 'failed' if child.returncode or failure else 'completed')
        reader = asyncio.create_task(consume())
        first_frame = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait({first_frame, reader}, timeout=35,
                               return_when=asyncio.FIRST_COMPLETED)
            if not ready.is_set():
                if await terminate(child):
                    failure = 'The analyzer did not stop by itself and was stopped. Unplug it and plug it in again before the next run.'
                await asyncio.wait_for(reader, 5)
                raise ValueError(failure or 'The analyzer gave no measurements. Check that it is connected and powered, then start again.')
        except asyncio.CancelledError:
            await terminate(child)
            await asyncio.wait_for(reader, 5)
            raise
        finally:
            first_frame.cancel()
            await asyncio.gather(first_frame, return_exceptions=True)
        return status()


async def stop():
    async with control:
        forced = await terminate(process) if process else False
        if reader:
            await asyncio.wait_for(reader, 5)
        if source_name == 'esp_sdr' and not release_confirmed:
            raise ValueError(failure or 'C5 idle restoration is not confirmed')
        if forced:
            raise ValueError('The analyzer did not stop by itself and was stopped. Unplug it and plug it in again before the next run.')
        return status()

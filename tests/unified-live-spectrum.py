#!/usr/bin/env python3
"""Shared observer sessions, startup rejection and graceful helper shutdown."""
import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, AsyncMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
import wc_live_spectrum as live

class Child:
    def __init__(self):
        self.returncode=None
        self.stdout=asyncio.StreamReader();self.stderr=asyncio.StreamReader();self.stderr.feed_eof()
        self.done=asyncio.Event();self.terminated=False
    async def wait(self):
        await self.done.wait();return self.returncode
    def terminate(self):
        self.terminated=True;self.returncode=0;self.stdout.feed_eof();self.done.set()
    def kill(self):
        self.terminate();self.returncode=-9

class Sessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        live.process=live.reader=live.latest=live.failure=live.run_id=None
        live.control=asyncio.Lock()
    async def test_usb_observers_share_reader_and_stop_waits_for_cleanup(self):
        child=Child()
        child.stdout.feed_data((json.dumps(dict(source='nxt2000',units='dBm',samples=[-90,None,-40],start_mhz=5900.,step_mhz=.1))+'\n').encode())
        with patch.object(live.wc_usb_spectrum,'devices',return_value=[Path('/fake-usb')]),patch.object(live.wc_results,'create',return_value={'id':'run'}),patch.object(live.wc_results,'finish') as finished,patch.object(live.asyncio,'create_subprocess_exec',new_callable=AsyncMock,return_value=child) as spawn:
            state=await live.start('6','nxt2000')
            self.assertEqual(state['frame']['samples'],[-90,None,-40])
            self.assertEqual(state['band'],'6')
            for _ in range(20): self.assertTrue(live.status()['active'])
            with self.assertRaisesRegex(ValueError,'already'): await live.start('5','wipry')
            spawn.assert_awaited_once()
            stopped=await live.stop()
            self.assertFalse(stopped['active']);self.assertTrue(child.terminated)
            finished.assert_called_once_with('run','completed')
    async def test_associated_station_refusal_precedes_process_or_run_creation(self):
        with patch.object(live.wc_wcn7850_spectrum,'radio_preflight',side_effect=RuntimeError('station is associated')),patch.object(live.wc_results,'create') as create,patch.object(live.asyncio,'create_subprocess_exec',new_callable=AsyncMock) as spawn:
            with self.assertRaisesRegex(RuntimeError,'associated'): await live.start('5')
            create.assert_not_called();spawn.assert_not_awaited()
    async def test_invalid_usb_samples_fail_and_terminate_without_ready(self):
        child=Child();child.stdout.feed_data(b'{"source":"wipry","units":"dBm","samples":[NaN]}\n')
        with patch.object(live.wc_usb_spectrum,'devices',return_value=[Path('/fake')]),patch.object(live.wc_results,'create',return_value={'id':'run'}),patch.object(live.wc_results,'finish') as finish,patch.object(live.asyncio,'create_subprocess_exec',new_callable=AsyncMock,return_value=child):
            # A failed reader must be surfaced before its 35-second startup timeout.
            with self.assertRaisesRegex(ValueError,'Invalid USB'):
                await asyncio.wait_for(live.start('5','wipry'), 1)
            self.assertTrue(child.terminated)
            finish.assert_called_with('run','failed')
    async def test_a_crashed_helper_gives_its_reason_without_the_traceback(self):
        child=Child();child.returncode=None;child.stdout.feed_eof();child.stderr=asyncio.StreamReader()
        child.stderr.feed_data(b'Traceback (most recent call last):\n  File "/usr/local/sbin/wc-usb-spectrum", line 1, in <module>\n    raise ValueError(\'x\')\n    ^^^^^\nwc_usb.SpectrumError: WiPry stopped\n\n')
        child.stderr.feed_eof();child.returncode=1;child.done.set()
        with patch.object(live.wc_usb_spectrum,'devices',return_value=[Path('/fake')]),patch.object(live.wc_results,'create',return_value={'id':'run'}),patch.object(live.wc_results,'finish'),patch.object(live.asyncio,'create_subprocess_exec',new_callable=AsyncMock,return_value=child):
            with self.assertRaises(ValueError) as refused: await asyncio.wait_for(live.start('5','wipry'), 1)
        self.assertEqual(str(refused.exception),'WiPry stopped')

if __name__=='__main__':unittest.main()

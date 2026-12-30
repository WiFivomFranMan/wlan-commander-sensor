#!/usr/bin/env python3
import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_legacy_streaming as streaming
import wc_resources

class Base:
    def __init__(self):
        self.clients={'client': {'proc': None, 'task': None}}
        self.started=False
        self.events=[]
    async def send_message_event(self,*event): self.events.append(event)
    async def start_streaming(self, websocket, interfaces, pcap_filter):
        self.started=True
        self.args=streaming.capture_args(self,websocket,['dumpcap','-i',interfaces[0]])
        self.clients[websocket]['proc']=object()
    async def stop_streaming(self,websocket): self.clients[websocket]['proc']=None
    def _center_frequency(self,freq,width): return freq+10

class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_never_reaches_capture_or_retuning(self):
        manager=streaming.reserved_manager(Base)()
        with patch.object(streaming,'radio',return_value='phy0'), patch.object(wc_resources,'call',side_effect=wc_resources.BusyError('Busy: Profiler')):
            await manager.start_streaming('client',['wlan0'],None)
        self.assertFalse(manager.started)
        self.assertEqual(manager.events[-1][2],'RESOURCE_BUSY')
        self.assertIn('Profiler',manager.events[-1][3])

    async def test_launch_and_retunes_are_guarded_then_stop_releases(self):
        manager=streaming.reserved_manager(Base)()
        requests=[]
        def broker(request):
            requests.append(request)
            return {'token':'a'*64} if request['op']=='acquire' else {}
        process=AsyncMock();process.returncode=0
        with patch.object(streaming,'radio',return_value='phy0'), patch.object(wc_resources,'call',side_effect=broker), patch.object(streaming.asyncio,'create_subprocess_exec',return_value=process) as spawn:
            await manager.start_streaming('client',['wlan0'],None)
            self.assertEqual(manager.args[:2],['/usr/local/sbin/wc-tools','run'])
            self.assertTrue(await manager._set_channel('wlan0',2412,20))
            self.assertEqual(spawn.call_args.args[:2],('/usr/local/sbin/wc-tools','guard'))
            await manager.start_streaming('client',['wlan0'],None)
            self.assertEqual(manager.events[-1][2],'RESOURCE_BUSY')
            await manager.stop_streaming('client')
            self.assertFalse(await manager._set_channel('wlan0',2437,20))
        self.assertEqual([r['op'] for r in requests],['acquire','validate','release'])
        self.assertFalse(manager._wc_leases)

    async def test_capture_failure_releases_pending_reservation(self):
        class Failed(Base):
            async def start_streaming(self,*args): raise OSError('spawn failed')
        manager=streaming.reserved_manager(Failed)()
        with patch.object(streaming,'radio',return_value='phy0'),patch.object(wc_resources,'call',return_value={'token':'a'*64}) as broker:
            with self.assertRaises(OSError): await manager.start_streaming('client',['wlan0'],None)
            self.assertEqual(broker.call_args.args[0]['op'],'release')
        self.assertFalse(manager._wc_interfaces)

    async def test_invalid_interface_is_rejected_before_broker_or_subprocess(self):
        manager=streaming.reserved_manager(Base)()
        with patch.object(wc_resources,'call') as broker:
            await manager.start_streaming('client',['../wlan0'],None)
            broker.assert_not_called()
        self.assertFalse(manager.started)

    def server(self):
        """A real server socket; the route is core's own: connect, then commands without another question."""
        from types import SimpleNamespace
        from fastapi import FastAPI, WebSocket
        class Core(Base):
            def __init__(self):
                super().__init__()
                self.clients={}
            async def connect(self,websocket):
                self.clients[websocket]={}
                await websocket.accept()
            async def send_event(self,websocket,event,code,data):
                await websocket.send_json({'type':'event','event':event,'code':code,'data':data})
            async def send_message_event(self,websocket,event,code,message):
                await self.send_event(websocket,event,code,{'message':message})
            async def disconnect(self,websocket): self.clients.pop(websocket,None)
        manager=streaming.reserved_manager(Core)()
        app=FastAPI()
        commands=[]
        @app.websocket('/capture')
        async def endpoint(websocket: WebSocket):
            await manager.connect(websocket)
            commands.append(await websocket.receive_text())
            await websocket.send_text('did '+commands[-1])
        async def verify_token(token):
            if token=='broken': raise OSError('token store unavailable')
            return SimpleNamespace(is_valid=token=='good',device_id=None,payload={'did':'phone'})
        app.state.token_manager=SimpleNamespace(verify_token=verify_token)
        return app,manager,commands

    def test_a_token_in_the_header_is_checked_before_the_socket_opens(self):
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        app,manager,commands=self.server()
        with TestClient(app) as client:
            for header in ('','Bearer ','Basic good','Bearer bad','Bearer broken'):
                with self.subTest(header=header), self.assertRaises(WebSocketDisconnect) as refused:
                    with client.websocket_connect('/capture',headers={'Authorization':header}): pass
                self.assertEqual(refused.exception.code,1008)
            with client.websocket_connect('/capture',headers={'Authorization':'Bearer good'}) as socket:
                socket.send_text('start')
                self.assertEqual(socket.receive_text(),'did start')
        self.assertEqual(commands,['start'])

    def test_a_token_as_the_first_message_works_as_in_newer_wlanpi_core(self):
        from fastapi.testclient import TestClient
        app,manager,commands=self.server()
        with TestClient(app) as client, client.websocket_connect('/capture') as socket:
            socket.send_json({'command':'auth','token':'good'})
            self.assertEqual(socket.receive_json(),{'type':'event','event':'status','code':'AUTH_OK','data':{'did':'phone'}})
            socket.send_text('start')
            self.assertEqual(socket.receive_text(),'did start')

    def test_no_command_runs_before_a_token(self):
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        app,manager,commands=self.server()
        good='{"command":"auth","token":"good"}'
        cases=[('{"command":"start"}','AUTH_REQUIRED'),('hello','AUTH_REQUIRED'),('[]','AUTH_REQUIRED'),('null','AUTH_REQUIRED'),
               ('{"command":"auth"}','AUTH_FAILED'),('{"command":"auth","token":["good"]}','AUTH_FAILED'),
               ('{"command":"auth","token":"bad"}','AUTH_FAILED'),('{"command":"auth","token":"broken"}','AUTH_FAILED')]
        with TestClient(app) as client:
            for path,first,code in [*(('/capture',*case) for case in cases),('/capture?token=good',good,'AUTH_TOKEN_IN_URL')]:
                with self.subTest(first=first,path=path), self.assertRaises(WebSocketDisconnect) as refused:
                    with client.websocket_connect(path) as socket:
                        socket.send_text(first)
                        socket.send_text('start')
                        self.assertEqual(socket.receive_json()['code'],code)
                        socket.receive_text()
                self.assertEqual(refused.exception.code,4401)
            with self.assertRaises(WebSocketDisconnect) as refused, client.websocket_connect('/capture') as socket:
                socket.send_bytes(good.encode())
                self.assertEqual(socket.receive_json()['code'],'AUTH_REQUIRED')
                socket.receive_text()
            self.assertEqual(refused.exception.code,4401)
            with patch.object(streaming,'AUTH_SECONDS',.05), self.assertRaises(WebSocketDisconnect) as refused:
                with client.websocket_connect('/capture') as socket:
                    self.assertEqual(socket.receive_json()['code'],'AUTH_TIMEOUT')
                    socket.receive_text()
            self.assertEqual(refused.exception.code,4401)
            with client.websocket_connect('/capture'): pass          # leaves without a word
        self.assertEqual(commands,[])
        self.assertEqual(manager.clients,{})

class Service(unittest.TestCase):
    def test_the_api_for_wlan_pi_apps_stays_on_the_network(self):
        unit=(Path(__file__).resolve().parents[1]/'packaging/unified/runtime/wlanpi-core.service').read_text()
        self.assertIn('--host 0.0.0.0 --port 31415 ',unit)

if __name__ == '__main__': unittest.main()

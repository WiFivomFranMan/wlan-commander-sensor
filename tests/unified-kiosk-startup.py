#!/usr/bin/env python3
"""Real loopback TLS/API startup gate; no host display or device changes."""
from pathlib import Path
import http.server
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
from wc_kiosk import console_ready


class Startup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory();cls.root=Path(cls.temp.name)
        cls.cert=cls.root/'cert.pem';key=cls.root/'key.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                        '-subj','/CN=slate-test.local','-addext','subjectAltName=DNS:slate-test.local',
                        '-keyout',str(key),'-out',str(cls.cert)],check=True,capture_output=True)
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.requested=(self.path,self.headers['Host'])
                self.send_response(self.server.status);self.end_headers();self.wfile.write(self.server.body)
            def log_message(self,*args):pass
        cls.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cls.cert,key)
        cls.server.socket=context.wrap_socket(cls.server.socket,server_side=True)
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close();cls.thread.join();cls.temp.cleanup()

    def probe(self,hostname='slate-test.local'):
        console_ready(hostname,self.cert,self.server.server_port)

    def test_ready_requires_the_published_identity_and_public_setup_api(self):
        self.server.status=200
        for body in (b'{"setup_required":true}',b'{"setup_required":false}'):
            self.server.body=body;self.probe()
        self.assertEqual(self.server.requested[0],'/api/v2/commander/setup/state')
        self.assertTrue(self.server.requested[1].startswith('slate-test.local'))

    def test_upstream_errors_and_invalid_or_oversized_bodies_never_launch_browser(self):
        for status,body in ((502,b'upstream unavailable'),(200,b'{"setup_required":"false"}'),
                            (200,b'[]'),(200,b'not json'),(200,b' '*5000)):
            self.server.status=status;self.server.body=body
            with self.subTest(status=status,body_bytes=len(body)),self.assertRaises(RuntimeError):self.probe()

    def test_the_browser_fetches_no_components(self):
        # The kiosk shows only the local console. With an uplink, Chromium's
        # component updater filled the RAM profile with ~88 MB of downloads.
        import ast
        tree=ast.parse((Path(__file__).resolve().parents[1]/'packaging/unified/runtime/wc_kiosk.py').read_text())
        flags={n.value for n in ast.walk(tree) if isinstance(n,ast.Constant) and isinstance(n.value,str) and n.value.startswith('--disable-')}
        self.assertTrue({'--disable-component-update','--disable-background-networking'}<=flags)

    def test_hostname_validation_remains_enabled(self):
        self.server.status=200;self.server.body=b'{"setup_required":false}'
        with self.assertRaises(ssl.SSLCertVerificationError):self.probe('wrong.local')


if __name__=='__main__':unittest.main()

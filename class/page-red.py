#!/usr/bin/env python3
"""The table as a web page on port 8088. It shows a saved capture and reads it again when the file changes.

Only the USB cable's address answers (198.18.42.1), so nobody else in the building sees the page.
To open it to the whole network, set MYTOOL_ADDRESS=0.0.0.0 in mytool.service. There is no password on it.
"""
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / '01-saved-capture'))
import mytool

ADDRESS, PORT = os.environ.get('MYTOOL_ADDRESS', '198.18.42.1'), 8088
BESIDE = HERE / 'clinic.pcap'                    # so on the sensor; in the repository it lies one folder further
CAPTURE = Path(os.environ.get('MYTOOL_CAPTURE', BESIDE if BESIDE.exists() else HERE.parent / '01-saved-capture/clinic.pcap'))
seen = {}


def rows():
    changed = CAPTURE.stat().st_mtime_ns
    if seen.get('changed') != changed:
        seen.update(changed=changed, rows=mytool.read(str(CAPTURE)))
    return seen['rows']


def page():
    # escape(): a network's name comes from a stranger. It must never become part of the page's code.
    lines = ''.join(('<tr style="background:#e5484d;color:#fff">' if row['channel'] in (2, 3, 4, 5, 7, 8, 9, 10) else '<tr>') + ''.join(f'<td>{escape(str(value))}</td>' for value in (
        row['name'], row['channel'], row['dbm'], row['beacons'], row['security'])) + '</tr>' for row in rows())
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>My sensor</title><style>body{{font:18px system-ui;margin:2em;background:#fff;color:#123}}td,th{{padding:.4em 1em;text-align:left;
border-bottom:1px solid #ccc}}</style><h1>My sensor</h1><p>From {escape(CAPTURE.name)}</p>
<table><tr><th>Name<th>Channel<th>dBm<th>Beacons<th>Security</tr>{lines}</table></html>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/':
            return self.send_error(404)
        try:
            body, status = page().encode(), 200
        except (OSError, SystemExit) as error:
            body, status = str(error).encode(), 500
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8' if status == 200 else 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass                                     # do not wear out the memory card with a line per visit


class Server(ThreadingHTTPServer):
    def server_bind(self):
        if sys.platform == 'linux':
            self.socket.setsockopt(socket.IPPROTO_IP, 15, 1)      # IP_FREEBIND: start also before the cable is plugged in
        super().server_bind()


if __name__ == '__main__':
    with Server((ADDRESS, PORT), Handler) as server:
        print(f'http://{ADDRESS}:{PORT}/', flush=True)
        server.serve_forever()

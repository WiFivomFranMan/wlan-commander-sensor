#!/usr/bin/env python3
"""What nginx tells the web API about a request comes from nginx, never from whoever sent it."""
from pathlib import Path
import re
import unittest

CONFIG = Path(__file__).resolve().parents[1] / 'packaging/unified/runtime/wc-portal.nginx'
# wc_portal.py believes these: who is asking, over which address, and that it was HTTPS.
SET_BY_NGINX = {'Host': '$host', 'X-Real-IP': '$remote_addr', 'X-WC-Ingress': '$server_addr', 'X-Forwarded-Proto': 'https'}


def locations(text):
    """{'location …': its lines}. The file has no blocks inside a location that pass requests on."""
    text = re.sub(r'(?m)^\s*#.*$', '', text)
    return {match[1].strip(): match[2] for match in re.finditer(r'(?m)^    location ([^{\n]+)\{(.*?)\}\s*$', text, re.S)}


class Headers(unittest.TestCase):
    def setUp(self):
        self.text = CONFIG.read_text()
        self.locations = locations(self.text)

    def test_every_location_that_reaches_the_api_sets_them(self):
        proxied = {name: body for name, body in self.locations.items() if 'proxy_pass' in body}
        self.assertEqual(len(proxied), self.text.count('proxy_pass '))
        self.assertGreaterEqual(len(proxied), 3)
        for name, body in proxied.items():
            with self.subTest(name):
                self.assertEqual({key: value for key, value in re.findall(r'proxy_set_header (\S+) (\S+);', body)
                                  if key in SET_BY_NGINX}, SET_BY_NGINX)
                self.assertIn('proxy_pass http://127.0.0.1:8444;', body)

    def test_the_local_metrics_are_not_served(self):
        self.assertEqual(self.locations['/internal/'].strip(), 'deny all;')


if __name__ == '__main__':
    unittest.main()

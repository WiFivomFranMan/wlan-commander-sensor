#!/usr/bin/env python3
"""The RADIUS log a read-only key may see (GET /radius/{engine}/logs) has no password or session key in it."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('WC_RUNTIME_ROOT', tempfile.mkdtemp(prefix='wc-run-'))
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime')]
import wc_radius_settings as settings  # noqa: E402

# Sample lines in the forms the two programs write; every value that must not come out starts with "hide".
LOG = '''(0)   User-Name = "guest"
(0)   User-Password = "hide01"
(0)   CHAP-Password = hide02
(0)   Cleartext-Password := "hide03"
(0) pap: Login attempt with password "hide04" (6)
(0) Login incorrect (pap: Cleartext password does not match): [guest/hide05] (from client wc_ap port 0)
(0) Login OK: [guest/hide]06] (from client wc_ap port 0 cli 02-00-5E-10-00-01)
(0)   MS-MPPE-Recv-Key = hide07
(0)   MS-MPPE-Send-Key = hide08
(0)   EAP-MSK = hide09
(0)   EAP-EMSK = hide10
(0)   MS-CHAP2-Response = hide11
(0)   NT-Password := hide12
(0)   Tunnel-Password:0 = "hide13"
client wc_ap { secret = "hide14"
shared secret "hide15" is short
wpa_psk = hide16
wpa_passphrase=hide17
Authorization: Basic hide18
-----BEGIN PRIVATE KEY-----
hide19
-----END PRIVATE KEY-----
managed user hide20 and client hide21
(1) Login OK: [guest/<via Auth-Type = eap>] (from client wc_ap port 0)
Ready to process requests'''


class Redaction(unittest.TestCase):
    def test_no_secret_comes_out_and_the_rest_does(self):
        model = {'users': {'a': {'password': 'hide20'}}, 'clients': {'b': {'secret': 'hide21'}}}
        with patch.object(settings.users, 'model', return_value=model), patch.object(settings, 'configured', return_value={}), \
                patch.object(settings.subprocess, 'run', return_value=Mock(stdout=LOG)):
            output = settings.logs('freeradius')['output']
        self.assertEqual([line for line in output.splitlines() if 'hide' in line], [])
        for kept in ('User-Name = "guest"', 'Cleartext password does not match', '[guest/[redacted]] (from client wc_ap port 0)',
                     '[guest/<via Auth-Type = eap>] (from client wc_ap port 0)', 'Ready to process requests'):
            self.assertIn(kept, output)


if __name__ == '__main__':
    unittest.main()

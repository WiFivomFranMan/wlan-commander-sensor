#!/usr/bin/env python3
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_diagnostics


class Diagnostics(unittest.TestCase):
    def test_argument_array_and_invalid_targets(self):
        with patch.object(wc_diagnostics.subprocess, 'run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as execute:
            self.assertEqual(wc_diagnostics.run('ping', 'example.org')['output'], 'ok')
            self.assertEqual(execute.call_args.args[0][-1], 'example.org')
            self.assertFalse(execute.call_args.kwargs.get('shell', False))
            for target in ('-v', 'example.org;id', '../../etc/passwd', 'a b'):
                with self.assertRaises(ValueError):
                    wc_diagnostics.run('ping', target)
            self.assertEqual(execute.call_count, 1)


if __name__ == '__main__':
    unittest.main()

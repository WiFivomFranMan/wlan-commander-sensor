#!/usr/bin/env python3
"""tools/check-text.py finds what must not be in a public text, and finds nothing in this repository."""
from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('check_text', ROOT / 'tools/check-text.py')
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

BAD = {
    'open task': '# TODO: later', 'date': '# measured 2026-09-01', 'name of an AI': '# written by Claude',
    'talk among authors': '# the signing agent asked for it', 'internal build': '# fails on candidate 25',
    'our laboratory': '# seen on the lab NanoPi', 'sales talk': '# an enterprise-grade check',
    'private address': 'HOST = "10.1.2.3"', 'home folder': 'PLACE = "/Users/somebody/x"', 'missing file': '# see tests/not-there.py',
}


def rules(name, text):
    return {row[1] for row in check.look(name, text)}


class Text(unittest.TestCase):
    def test_this_repository_has_none_of_it(self):
        out = io.StringIO()
        with redirect_stdout(out):
            wrong = check.main([])
        self.assertFalse(wrong, out.getvalue())

    def test_every_rule_finds_its_example(self):
        self.assertEqual(set(BAD), {*check.RULES, 'missing file'})
        for rule, line in BAD.items():
            with self.subTest(rule):
                self.assertEqual(rules('packaging/x.py', line + '\n'), {rule})

    def test_docstrings_shell_comments_and_documents_are_read(self):
        self.assertEqual(rules('packaging/x.py', 'def f():\n    """TODO"""\n'), {'open task'})
        self.assertEqual(rules('packaging/x', '#!/bin/sh\n# TODO\n'), {'open task'})
        self.assertEqual(rules('x.md', 'See [this](not-there.md).\n'), {'missing file'})

    def test_commands_to_copy_have_no_comment_behind_them(self):
        # The terminal of a Mac takes "# all of them" as more words of the command.
        for path in ROOT.rglob('*.md'):
            if {'node_modules', '.venv'} & set(path.parts):
                continue
            for kind, block in re.findall(r'^```(\w*)[^\n]*\n(.*?)^```', path.read_text(), re.S | re.M):
                if kind in ('', 'sh', 'bash'):
                    self.assertNotRegex(block, r'(?m)^\S.* +# ', path)

    def test_code_and_good_text_pass(self):
        self.assertEqual(rules('packaging/x.py', 'day = "2026-09-01"  # the first release\n'), set())
        self.assertEqual(rules('packaging/x', '#!/bin/sh\nmktemp /tmp/a.XXXXXX\n'), set())
        self.assertEqual(rules('packaging/x.py', '# FAT has no journal: write in place (tests/test_text.py)\n'), set())


if __name__ == '__main__':
    unittest.main()

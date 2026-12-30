#!/usr/bin/env python3
"""A command install-runtime.py links into a bin directory must point at a file it installs executable.

Otherwise systemd fails with 203/EXEC. A board whose only network is Wi-Fi would never join it.
"""
import ast
from pathlib import Path
import unittest

INSTALLER = Path(__file__).resolve().parents[1] / 'packaging/unified/install-runtime.py'


def calls(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name:
            yield node


def literal(node):
    try:
        return ast.literal_eval(node)
    except ValueError:
        return None


class RuntimeLinks(unittest.TestCase):
    def test_every_bin_link_targets_an_executable_install(self):
        tree = ast.parse(INSTALLER.read_text())
        modes = {}
        for call in calls(tree, 'put'):
            if len(call.args) >= 2 and isinstance(literal(call.args[1]), str):
                mode = literal(call.args[2]) if len(call.args) >= 3 else 0o755   # put()'s default
                modes[literal(call.args[1])] = mode
        checked = 0
        for call in calls(tree, 'link'):
            target, value = (literal(a) for a in call.args[:2])
            if not (isinstance(target, str) and isinstance(value, str) and ('/bin/' in target or '/sbin/' in target)):
                continue
            if value not in modes:
                continue                     # a link to something this installer does not write
            checked += 1
            self.assertTrue(modes[value] & 0o111, '%s links to %s, installed %o' % (target, value, modes[value]))
        self.assertGreater(checked, 0, 'no bin links found; the parser no longer matches install-runtime.py')


if __name__ == '__main__':
    unittest.main()

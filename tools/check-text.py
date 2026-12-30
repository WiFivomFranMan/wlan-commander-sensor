#!/usr/bin/env python3
"""Look for text that does not belong in a public repository. Runs with the tests, in about two seconds.

    python3 tools/check-text.py          every file that git knows
    python3 tools/check-text.py FILE...  only these

It reads comments, docstrings and documents, not the code itself. What it looks for is in RULES; why, and what to
write instead, is in CONTRIBUTING.md. There is no list of exceptions for single lines: change the text.
"""
import ast
import io
from pathlib import Path
import re
import subprocess
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[1]
FOLDERS = 'boards|tests|packaging|tools|vendor|userpatches|class|Architecture-Documentation'
AI_FILES = ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md', 'CONTRIBUTING.md', 'class/', 'tools/sensor-mcp/README.md', 'tools/check-text.py')
OWN = ('tools/check-text.py', 'tests/test_text.py')                 # these have to name what they look for
NOT_OURS = ('packaging/unified/portal/console/', 'packaging/unified/console/package-lock.json', 'tools/sensor-mcp/requirements.lock',
            'vendor/wlanpiplus/source-codes/kali-arm/LICENSE', 'vendor/wlanpiplus/packaging/ab/LICENSE.wlanpi')

# name: (pattern, files it does not apply to, what to do)
RULES = {
    'open task': (r'\b(TODO|FIXME|HACK|XXX|WIP)\b', ('CONTRIBUTING.md',), 'do it, or open an issue'),
    'date': (r'\b20(2[5-9]|[3-9]\d)-(?!01-01)[01]\d-[0-3]\d\b', (),
             'keep the reason, drop the date: git knows when'),
    'name of an AI': (r'(?i)\b(claude|codex|gemini|chatgpt|gpt-?\d|copilot)\b', AI_FILES, 'describe the code, not who wrote it'),
    'talk among authors': (r'(?i)\b((signing|publishing|review|other|A/B) agent|team lead|product owner|the brief\b(?! card)|as requested|'
                           r'your decision|roadmap #|decision \d+[a-z]?\b)', (), 'write for a reader who was not there'),
    'internal build': (r'(?i)\bcandidate[ -]?\d+|\bRC[ -]?[0-9a-f]{7,}|\b\d+\.\d+\.\d+ candidate|\bbuild-host\b', (), 'name the published version, or none'),
    'our laboratory': (r'(?i)\b(the|our|my|a) lab (unit|board|sensor|phone|nanopi|pi|pro)s?\b|\b(?-i:WC-[a-z0-9]+-)(?!00aa|abcdef|123456)[0-9a-f]{3,6}\b',
                       (), 'say what kind of board it is'),
    'sales talk': (r'(?i)\b(enterprise-grade|state-of-the-art|cutting-edge|world-class|blazing|seamless(ly)?|best-in-class|battle-tested|'
                   r'production-ready|next-generation|effortless(ly)?)\b', (), 'say what it does'),
    'private address': (r'(?<![\d.])(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.(?!1\.0\b)\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])',
                        ('tests/', 'vendor/wlanpiplus/packaging/wc-update/test_wc_update.py', 'packaging/unified/runtime/wc_modes.py',
                         'Architecture-Documentation/unified/tailscale-component.md'), 'use 192.0.2.x'),
    'home folder': (r'/(Users|home)/(?!wlanpi\b|orb\b|wc-panel\b|alice\b|capture\.pcap|YOU\b|\.device-info)[A-Za-z][\w.-]*', (), 'use /home/wlanpi'),
}
EVERYWHERE = ('private address', 'home folder')                     # also in the code, not only in its comments


def comments(name, text):
    """(line number, text) of what is written for people."""
    if name.endswith('.md'):
        return list(enumerate(text.splitlines(), 1))
    if name.endswith('.py') or re.match(r'#!.*python', text):
        found = [(t.start[0], t.string) for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast.get_docstring(node) is not None:
                first = node.body[0].lineno
                found += enumerate(node.body[0].value.value.splitlines(), first)
        return sorted(found)
    if name.endswith(('.json', '.html')):
        return []
    return [(n, line) for n, line in enumerate(text.splitlines(), 1) if re.match(r'\s*(#|//|/?\*)|.*\s(#|//|/\*) ', line)]


def missing(name, line):
    """Files of this repository that a text points to and that are not there."""
    if name.endswith('.md'):
        for target in re.findall(r'\]\(([^)#\s]+)[^)]*\)', line):
            if '://' not in target and not (ROOT / name).parent.joinpath(target).exists():
                yield target
    for target in re.findall(rf'(?<![\w/.-])((?:{FOLDERS})/[\w./-]*\w\.(?:py|md|sh|tsx|ts|mjs|json|conf|service))\b', line):
        if not any((folder / target).exists() for folder in (ROOT / name).parents if folder.is_relative_to(ROOT)):
            yield target


def look(name, text):
    """[(line, rule, what was found, what to do)]"""
    if name in OWN or name.startswith(NOT_OURS):
        return []
    found = []
    written = comments(name, text)
    for rule, (pattern, exempt, advice) in RULES.items():
        if not (exempt and name.startswith(exempt)):
            for number, line in enumerate(text.splitlines(), 1) if rule in EVERYWHERE else written:
                found += [(number, rule, m[0], advice) for m in re.finditer(pattern, line)]
    for number, line in written:
        found += [(number, 'missing file', target, 'point to something that is here') for target in missing(name, line)]
    return sorted(set(found))


def main(names):
    if not names:
        names = subprocess.run(['git', 'ls-files'], cwd=ROOT, check=True, capture_output=True, text=True).stdout.splitlines()
    wrong = 0
    for name in names:
        try:
            text = (ROOT / name).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue                                                # a picture, a capture, a deleted file
        for number, rule, what, advice in look(name, text):
            print(f'{name}:{number}: {rule}: {what!r}: {advice}')
            wrong += 1
    print(f'{wrong} to change' if wrong else 'nothing to change')
    return bool(wrong)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

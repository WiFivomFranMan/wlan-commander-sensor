#!/usr/bin/env python3
"""Run the tests that need no sensor and no radio. About a minute.

    python3 tools/test.py              every suite, several at once
    python3 tools/test.py portal time  only suites with these words in their name
    python3 tools/test.py --list       names only

Set up once:  python3 -m venv .venv && .venv/bin/pip install -r tests/requirements.txt
then use .venv/bin/python instead of python3. Each suite is one file in tests/ and also runs alone.
A suite that needs Linux says so and is skipped on a Mac. Nothing here talks to a sensor.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
SUITES = json.loads((ROOT / 'tests/suites.json').read_text())


def run(name):
    info, started = SUITES[name], time.monotonic()
    if info.get('linux') and sys.platform != 'linux':
        return name, 'skipped', 'needs Linux', 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', WLC_PYTHON=sys.executable)
    try:
        done = subprocess.run([sys.executable, str(ROOT / name)], cwd=ROOT, capture_output=True, text=True,
                              timeout=300, env=env)
        code, log = done.returncode, done.stdout + done.stderr
    except subprocess.TimeoutExpired:
        code, log = 1, 'took longer than 300 seconds'
    count = re.search(r'Ran (\d+) tests?', log)
    return name, 'ok' if code == 0 else 'FAILED', log if code else (count[1] + ' tests' if count else ''), time.monotonic() - started


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('words', nargs='*')
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--jobs', type=int, default=max(2, (os.cpu_count() or 2) // 2))
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        sys.exit('Python 3.11 or newer is needed; the sensor has 3.13')
    names = [n for n in SUITES if not args.words or any(w in n for w in args.words)]
    if args.list:
        print('\n'.join(names))
        return 0
    if not names:
        sys.exit('no suite has that name; see --list')
    failed, tests, skipped = [], 0, 0
    with ThreadPoolExecutor(args.jobs) as pool:
        for name, result, text, seconds in pool.map(run, names):
            print(f'{result:8} {name}  {text if result != "FAILED" else ""}  {seconds:.1f} s', flush=True)
            if result == 'FAILED':
                failed.append((name, text))
            skipped += result == 'skipped'
            tests += int(text.split()[0]) if result == 'ok' and text else 0
    for name, text in failed:
        print(f'\n===== {name}\n{text[-3000:]}')
    print(f'\n{len(names) - len(failed) - skipped} suites passed ({tests} tests), {len(failed)} failed, {skipped} skipped')
    return bool(failed)


if __name__ == '__main__':
    sys.exit(main())

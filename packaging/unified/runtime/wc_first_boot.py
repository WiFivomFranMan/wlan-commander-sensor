#!/usr/bin/python3
"""Read-only first-boot status for the app: storage sizing and slot B preparation.

Sources, both written by other components and only read here:
  /run/wc-fresh/status.json      the initramfs sizing worker's last status, carried
                                 into the running system when /run moves at switch_root
  /data/wlan-commander/slot-prepare/state.json   wc-prepare-slot's durable progress

The same document is served by `wc-first-boot status` (JSON on stdout, root) and
GET /api/v1/commander/first-boot on the sensor API (Bearer authentication). Fields are a fixed vocabulary; worker
errors are reported as their reason text, never as tracebacks.

  storage.state   'ready' | 'preparing' | 'error' | 'not-sized'   (the initramfs work)
  storage.result  e.g. FRESH_IMAGE_PROVISIONED, ALREADY_PROVISIONED_UNCHANGED,
                  EXISTING_LAYOUT_UNCHANGED, ROOT_SIZE_UNCHANGED
  storage.first_boot_seconds   blocking time of the sizing run, this boot only
  storage.steps   [{step, title, at_seconds}] as shown on the console
  slot_b.phase    'not-needed' | 'waiting' | 'blocked' | 'copying' | 'copied' | 'prepared'
                  | 'done' | 'superseded' | 'failed'
                  'blocked': wc-prepare-slot stopped this boot before recording progress
                  (reason says why, e.g. unverified hardware); it retries next boot
  slot_b.percent  copy progress while copying
"""
import json
from pathlib import Path
import sys

STATUS = Path('/run/wc-fresh/status.json')
TRANSACTION = Path('/run/wc-fresh/transaction.json')
SLOT_STATE = Path('/data/wlan-commander/slot-prepare/state.json')
BLOCKED = Path('/run/wc-fresh/slot-prepare-blocked')
RESULTS = ('FRESH_IMAGE_PROVISIONED', 'ALREADY_PROVISIONED_UNCHANGED', 'EXISTING_LAYOUT_UNCHANGED',
           'ROOT_SIZE_UNCHANGED', 'CAPACITY_OUTSIDE_LOADER_PROFILE_UNCHANGED', 'LEGACY_LOADER_UNCHANGED')
PHASES = ('copying', 'copied', 'prepared', 'done', 'superseded', 'failed')


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {'unreadable': True}


def status(status_path=STATUS, transaction_path=TRANSACTION, slot_path=SLOT_STATE, blocked_path=BLOCKED):
    worker = _read(status_path)
    storage = dict(state='not-sized', result=None, first_boot_seconds=None, steps=[], board=None, reason=None)
    if isinstance(worker, dict) and not worker.get('unreadable'):
        state = worker.get('state')
        storage['state'] = state if state in ('ready', 'preparing', 'error') else 'not-sized'
        result = worker.get('result') if isinstance(worker.get('result'), dict) else {}
        if result.get('status') in RESULTS:
            storage['result'] = result['status']
        if result.get('status') == 'FRESH_IMAGE_PROVISIONED':
            storage['first_boot_seconds'] = worker.get('elapsed_seconds')
        steps = worker.get('steps')
        if isinstance(steps, list):
            storage['steps'] = [dict(step=s.get('step'), title=str(s.get('title'))[:80], at_seconds=s.get('at_seconds'))
                                for s in steps[:8] if isinstance(s, dict)]
        if isinstance(worker.get('board'), str):
            storage['board'] = worker['board'][:40]
        if storage['state'] == 'error':
            storage['reason'] = str(worker.get('reason', ''))[:300]
    slot = dict(phase='not-needed', percent=None, reason=None)
    if _read(transaction_path) is not None:
        prepared = _read(slot_path)
        if prepared is None:
            slot['phase'] = 'waiting'
        elif isinstance(prepared, dict) and prepared.get('phase') in (*PHASES, 'verified'):
            # 'verified' lasts some seconds and says no more to an owner than 'copied', which the apps know.
            slot['phase'] = 'copied' if prepared['phase'] == 'verified' else prepared['phase']
            used, cursor = prepared.get('used_bytes'), prepared.get('cursor')
            if slot['phase'] == 'copying' and isinstance(used, int) and used and isinstance(cursor, int):
                # The cursor counts down over the slot; used bytes bound it.
                slot['percent'] = max(0, min(99, round(100 * (1 - cursor / (4608 * 1024**2)))))
            if 'reason' in prepared:
                slot['reason'] = str(prepared['reason'])[:300]
        if slot['phase'] in ('waiting', 'copying', 'copied', 'prepared'):
            try:
                blocked = Path(blocked_path).read_text().strip()
            except OSError:
                blocked = ''
            if blocked:
                slot['phase'], slot['reason'] = 'blocked', blocked[:300]
    return dict(schema=1, storage=storage, slot_b=slot)


def main():
    if sys.argv[1:] != ['status']:
        sys.exit('usage: wc-first-boot status')
    print(json.dumps(status(), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()

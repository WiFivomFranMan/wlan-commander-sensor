"""Live runtime state: RAM-backed, rewritten freely, never fsynced.

Durable state (settings, keys, identity, results) belongs on /data and goes
through wc_identity.atomic(). State that only matters while the sensor runs
(heartbeats, progress, holds, caches) goes through live_write() here, so a
loop never pays a storage commit. tests/unified-write-budget.py measures
what the periodic parts write.
"""
import os
from pathlib import Path

# Tests point this at a temporary directory; services never set it.
ROOT = Path(os.environ.get('WC_RUNTIME_ROOT') or '/run')


def path(*parts):
    return ROOT.joinpath(*parts)


def live_write(target, text, mode=0o600):
    """Replace target under ROOT atomically (rename), without fsync."""
    target = Path(target)
    base = ROOT.resolve()
    if not target.parent.resolve().is_relative_to(base) and not target.resolve().is_relative_to(base):
        raise ValueError('Live state must be written under ' + str(ROOT))
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name('.' + target.name + '.new')
    with temporary.open('w') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(text)
    os.replace(temporary, target)

"""Bounded, non-sensitive job progress shared by API and touchscreen."""
import json
from pathlib import Path
import re
import time
import wc_radius
from wc_identity import atomic


# Live progress is rewritten up to four times a second during a transfer, so it
# lives in RAM. The final phase is also kept on DATA, so a finished job still
# shows its phase history after a reboot.
RUNTIME = ('wc-radius', 'progress')
TERMINAL = {'Completed', 'Failed', 'Cancelled', 'Interrupted', 'Stopped'}


def write(identifier, phase, **metrics):
    if not re.fullmatch(r'[0-9a-f]{32}', identifier):
        return
    safe = {k:v for k,v in metrics.items() if k in ('bytes','total_bytes','direction','elapsed_seconds','percent')}
    previous=read(identifier) or {}
    history=previous.get('history',[])
    if previous.get('phase')!=phase:
        history=[*history,{'phase':phase,'time':time.time()}][-24:]
    text = json.dumps({'phase':phase,'updated':time.time(),'history':history,**safe},allow_nan=False)
    import wc_runtime
    wc_runtime.live_write(wc_runtime.path(*RUNTIME, identifier+'.json'), text, mode=0o640)
    if phase in TERMINAL:
        root = wc_radius.DATA/'progress'; root.mkdir(parents=True, exist_ok=True, mode=0o750)
        atomic(root/(identifier+'.json'), text)


def read(identifier):
    if not re.fullmatch(r'[0-9a-f]{32}', identifier):
        return None
    import wc_runtime
    for path in (wc_runtime.path(*RUNTIME, identifier+'.json'), wc_radius.DATA/'progress'/(identifier+'.json')):
        try:
            return json.loads(path.read_text()) if path.stat().st_size<8192 else None
        except (OSError,ValueError):
            continue
    return None

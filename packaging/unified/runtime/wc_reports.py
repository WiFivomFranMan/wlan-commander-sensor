"""Small, persistent reports shared by the portal and native clients."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets

ROOT = Path('/data/reports')
ID = re.compile(r'^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}$')


def save_speed(download_mbps, upload_mbps, source='browser'):
    if source != 'browser' or not all(isinstance(v, (float, int)) and 0 <= v <= 100000
                                      for v in (download_mbps, upload_mbps)):
        raise ValueError('invalid speed result')
    now = datetime.now(timezone.utc)
    identifier = now.strftime('%Y%m%dT%H%M%SZ') + '-' + secrets.token_hex(6)
    item = {'id': identifier, 'kind': 'lan-speed', 'source': source,
            'created_at': now.isoformat(), 'download_mbps': round(download_mbps, 2),
            'upload_mbps': round(upload_mbps, 2)}
    directory = ROOT / 'speed'
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / (identifier + '.json')
    with path.open('x') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(item, stream, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    return item


def list_reports():
    directory = ROOT / 'speed'
    if not directory.exists():
        return []
    return [json.loads(path.read_text()) for path in
            sorted(directory.glob('*.json'), reverse=True)[:100] if ID.fullmatch(path.stem)]


def delete_report(identifier):
    if not ID.fullmatch(identifier):
        raise ValueError('invalid report identifier')
    path = ROOT / 'speed' / (identifier + '.json')
    if not path.is_file():
        raise ValueError('report not found')
    path.unlink()
    return {'deleted': identifier}

"""Authenticated downloads of the checked C5 image and corresponding sources."""
import hashlib
import json
import re
from pathlib import Path
import zipfile

ROOT = Path('/usr/share/wc-c5')
FILES = {'manifest': 'manifest.json', 'image': 'c5-all-in-one-image.zip', 'source': 'c5-all-in-one-source.tar.xz'}


def verify(root=None):
    root = ROOT if root is None else Path(root)
    manifest = json.loads((root/'manifest.json').read_text())
    if manifest.get('chip') != 'esp32c5' or manifest.get('experimental') is not True:
        raise ValueError('Invalid C5 firmware manifest')
    # Without it no board could be told to be older or newer (wc_c5_updater.refuse_older).
    if not re.fullmatch(r'20[0-9]{2}\.[0-9]{1,2}\.[0-9]{1,3}', manifest.get('version') or ''):
        raise ValueError('The C5 firmware manifest names no version')
    for name in ('image', 'source'):
        path = root/FILES[name]
        record = manifest['downloads'][name]
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if record['file'] != path.name or path.stat().st_size != record['bytes'] or digest != record['sha256']:
            raise ValueError('C5 '+name+' download differs from its manifest')
    with zipfile.ZipFile(root/FILES['image']) as archive:
        if archive.testzip() is not None:
            raise ValueError('Corrupt C5 image archive')
        regions = manifest['regions']
        if sorted(r['offset'] for r in regions) != [8192, 32768, 57344, 65536]:
            raise ValueError('Invalid C5 flash regions')
        ordered = sorted(regions, key=lambda r:r['offset'])
        for index, region in enumerate(ordered):
            offset, size, name = region['offset'], region['bytes'], region['file']
            boundary = ordered[index+1]['offset'] if index+1 < len(ordered) else 4194304
            if (type(offset) is not int or type(size) is not int or size <= 0
                or offset + ((size+4095)//4096)*4096 > boundary
                or not isinstance(name,str) or Path(name).name != name
                or not re.fullmatch('[0-9a-f]{64}',region['sha256'])):
                raise ValueError('Invalid or overlapping C5 flash region')
            data = archive.read(name)
            if len(data) != size or hashlib.sha256(data).hexdigest() != region['sha256']:
                raise ValueError('C5 firmware region differs from manifest')
            if offset in (8192,65536) and (len(data)<24 or data[0]!=0xe9 or int.from_bytes(data[12:14],'little')!=23):
                raise ValueError('C5 executable image targets another chip')
            if offset==65536 and region['sha256']!=manifest['app_sha256']:
                raise ValueError('C5 application and manifest hashes differ')
    return manifest


def download(kind):
    if kind not in FILES:
        raise ValueError('Unknown firmware download')
    path = ROOT/FILES[kind]
    if not path.is_file() or path.is_symlink():
        raise OSError('C5 firmware download is not installed')
    return path

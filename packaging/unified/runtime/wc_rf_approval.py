"""Verify device approvals offline; administrators alone possess the signing key."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path('/data/config/rf-approvals')
PUBLIC_KEY = Path(__file__).with_name('rf-public-key.pem')
URL = 'https://pcapai.app/rf-approval/'
WARNING = ('RF output can disrupt nearby networks and trigger DFS channel changes. '
           'Use only inside a verified RF shielded enclosure / Faraday cage or a properly '
           'terminated conducted test setup. Approval does not verify shielding.')
MAX_SESSION_MS = 900000


def board_id(board):
    if not isinstance(board, str) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', board):
        raise ValueError('Invalid board MAC')
    return board.lower()


def verify(permit, board):
    board = board_id(board)
    if not isinstance(permit, str) or not re.fullmatch(r'WRF1\.[A-Za-z0-9_-]{48}\.[A-Za-z0-9_-]{86}', permit):
        raise PermissionError('Invalid device approval permit')
    parts = permit.split('.')
    payload, signature = (base64.urlsafe_b64decode(p + '=' * (-len(p) % 4)) for p in parts[1:])
    if any(base64.urlsafe_b64encode(v).decode().rstrip('=') != p for v, p in zip((payload, signature), parts[1:])):
        raise PermissionError('Noncanonical device approval permit')
    seconds = int.from_bytes(payload[32:36], 'big')
    if (len(payload) != 36 or len(signature) != 64 or payload[:8] != b'WLCRF001'
        or payload[8:14] != bytes.fromhex(board.replace(':', '')) or payload[14:16] != b'\0\7'
        or not 1 <= seconds <= 900):
        raise PermissionError('Approval does not authorize this device')
    def integer(raw):
        raw = raw.lstrip(b'\0') or b'\0'
        if raw[0] & 128:
            raw = b'\0'+raw
        return b'\x02'+bytes([len(raw)])+raw
    values = integer(signature[:32])+integer(signature[32:])
    der = b'\x30'+bytes([len(values)])+values
    # OpenSSL is already present in the pinned Sensor image. No shell or external network.
    with tempfile.TemporaryDirectory(prefix='wc-rf-verify-') as directory:
        path = Path(directory)/'signature.der'
        path.write_bytes(der)
        result = subprocess.run(['openssl','dgst','-sha256','-verify',str(PUBLIC_KEY),'-signature',str(path)],
                                input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    if result.returncode:
        raise PermissionError('Device approval signature is invalid')
    return {'approved':True, 'board':board, 'max_session_ms':seconds*1000,
            'approval_id':payload[16:32].hex()}


def path_for(board):
    return ROOT/(board_id(board).replace(':', '')+'.json')


def permit_for(board):
    try:
        path = path_for(board)
        if path.is_symlink():
            raise PermissionError('Invalid approval storage')
        return json.loads(path.read_text())['permit']
    except (FileNotFoundError, KeyError, ValueError):
        raise PermissionError('Web admin device approval is required before RF use') from None


def status(board):
    try:
        return {**verify(permit_for(board), board), 'approval_url':URL, 'warning':WARNING}
    except (PermissionError, OSError, subprocess.SubprocessError):
        return {'approved':False, 'board':board_id(board), 'max_session_ms':MAX_SESSION_MS,
                'approval_url':URL, 'warning':WARNING}


def install(board, permit):
    value = verify(permit, board)
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.approval-', dir=ROOT)
    try:
        with os.fdopen(fd, 'w') as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump({'permit':permit}, out)
            out.flush(); os.fsync(out.fileno())
        os.replace(temporary, path_for(board))
        directory = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)                   # the rename itself survives a power cut
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return value


def require(request):
    if request.get('shielding_ack') is not True:
        raise PermissionError('A fresh RF shielding acknowledgement is required for each run')
    board = board_id(request.get('board'))
    return verify(permit_for(board), board)


def features():
    """Owner discovery uses verified saved grants; never opens a USB device."""
    boards = []
    for path in ROOT.glob('*.json'):
        if not re.fullmatch(r'[0-9a-f]{12}\.json', path.name) or path.is_symlink():
            continue
        board = ':'.join(path.stem[i:i+2] for i in range(0, 12, 2))
        if status(board)['approved']:
            boards.append(board)
    return {'enabled': ['rf-tests'] if boards else [], 'boards': sorted(boards)}


def install_access(code):
    # Only the existing signed permit format is accepted. Its payload identifies
    # the board; verify() authenticates every field before anything is saved.
    if not isinstance(code, str) or not re.fullmatch(r'WRF1\.[A-Za-z0-9_-]{48}\.[A-Za-z0-9_-]{86}', code):
        raise PermissionError('Invalid device access code')
    payload = base64.urlsafe_b64decode(code.split('.')[1])
    board = ':'.join(f'{v:02x}' for v in payload[8:14])
    value = install(board, code)
    return {'installed': True, 'board': value['board'], 'enabled': ['rf-tests']}

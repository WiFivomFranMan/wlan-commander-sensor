#!/usr/bin/python3
"""Signed-image recovery capability checks; no partition/selector writes.

The marker is authenticated by the containing signed OTA and boot-tree hash,
not by its mere presence. It binds boot bytes and the updater enforcement code.
Build-time stamping additionally checks the actual extracted initramfs sources.
Legacy loaders do not acquire a new requirement merely by installing this file.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

import contract

MARKER='wc-storage-recovery.json'
CMDLINE=Path('/proc/cmdline')
API='early-storage/v1'
ENFORCERS=('wc_ab.py','wc_storage_boot.py')
FIELDS={'schema','capability','bootloader_abi','kernel_release','supported_boards',
        'image_sha256','initrd_sha256','root_enforcers'}


def required(state,cmdline=None):
    if state.get('board')!='nanopi-zero2':return False
    text=CMDLINE.read_text() if cmdline is None else cmdline
    flags=[token.partition('=')[2] for token in text.split() if token.partition('=')[0]=='wc.storage_guard']
    if not flags:return False
    if flags!=['1']:raise ValueError('unknown or ambiguous storage recovery guard')
    return True


def _identity(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _read(path,limit):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=limit:
            raise ValueError('invalid recovery capability asset: '+str(path.name))
        data=bytearray()
        while len(data)<before.st_size:
            block=os.read(fd,min(65536,before.st_size-len(data)))
            if not block:raise ValueError('truncated recovery capability asset')
            data.extend(block)
        if _identity(os.fstat(fd))!=_identity(before):raise ValueError('recovery capability asset changed')
        return bytes(data)
    finally:os.close(fd)


def _hash(path,limit):
    # Boot assets are bounded but can be much larger than a marker. Stream
    # their digests instead of allocating the complete initramfs in RAM.
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=limit:
            raise ValueError('invalid recovery boot asset: '+str(path.name))
        digest=hashlib.sha256();count=0
        while block:=os.read(fd,65536):
            count+=len(block)
            if count>before.st_size:raise ValueError('recovery boot asset grew')
            digest.update(block)
        if count!=before.st_size or _identity(os.fstat(fd))!=_identity(before):raise ValueError('recovery boot asset changed')
        return digest.hexdigest()
    finally:os.close(fd)


def _unique(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError('duplicate recovery capability field')
        value[key]=item
    return value


def validate(value):
    if type(value) is not dict or set(value)!=FIELDS:raise ValueError('invalid recovery capability fields')
    for key,wanted in dict(schema=1,capability=API,bootloader_abi=contract.BOOT_ABI,kernel_release=contract.KERNEL).items():
        if type(value[key]) is not type(wanted) or value[key]!=wanted:raise ValueError('incompatible recovery capability '+key)
    if value['supported_boards']!=['nanopi-zero2']:raise ValueError('unqualified recovery board set')
    enforcers=value['root_enforcers']
    if type(enforcers) is not dict or set(enforcers)!=set(ENFORCERS):raise ValueError('missing recovery updater enforcement')
    for digest in [value['image_sha256'],value['initrd_sha256'],*enforcers.values()]:
        if not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest):raise ValueError('invalid recovery capability digest')
    return value


def require_candidate(boot,state):
    boot=Path(boot);path=boot/MARKER
    if not path.exists():
        if required(state):raise ValueError('update held: boot files lack the required early storage recovery runtime')
        return None
    value=validate(json.loads(_read(path,16384),object_pairs_hook=_unique))
    if required(state) and state['board'] not in value['supported_boards']:
        raise ValueError('update held: recovery runtime does not cover this board')
    if (_hash(boot/'Image',128*1024**2)!=value['image_sha256']
            or _hash(boot/'initrd.img',128*1024**2)!=value['initrd_sha256']):
        raise ValueError('update held: recovery kernel/initramfs capability differs from boot bytes')
    return value


def require_root(root,value):
    if value is None:return
    validate(value);folder=Path(root)/'usr/local/lib/wc-unified'
    for name,digest in value['root_enforcers'].items():
        if _hash(folder/name,4*1024**2)!=digest:raise ValueError('update held: missing or stale recovery enforcement '+name)


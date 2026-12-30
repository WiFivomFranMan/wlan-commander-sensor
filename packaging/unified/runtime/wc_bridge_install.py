"""Run the unchanged signed-package guard against the measured source kernel.

A kernel prerequisite updates the image validator before the running image. On
retry, package compatibility still belongs to that running source image. The
original installer retains signature, boot, owner, metadata and package checks.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import runpy
import stat
import sys

INSTALLER = 'usr/local/sbin/wc-install-deb'


def install(root=Path('/'), kernel=None, invoke=None, contract_module=None):
    root=Path(root)
    if contract_module is None:
        import contract as contract_module
    kernel=kernel or os.uname().release
    release=dict(line.split('=',1) for line in (root/'etc/wlan-commander-release').read_text().splitlines() if '=' in line)
    source=release.get('WC_KERNEL')
    if (release.get('WC_PRODUCT')!='wlan-commander-sensor'
            or release.get('WC_LAYOUT')!='unified-ab-v2' or source!=kernel):
        raise ValueError('Running image/kernel does not match the package installer')
    if source!=contract_module.KERNEL and not (
            release.get('WC_VERSION') in ('2.1.36','2.1.37')
            and source=='7.3.0-rc1+' and contract_module.KERNEL=='7.3.0+'):
        raise ValueError('No qualified package-installer kernel transition')
    path=root/INSTALLER
    baseline=json.loads(gzip.decompress((root/'usr/share/wc-unified/base-manifest.json.gz').read_bytes()))['entries'].get(INSTALLER)
    info=path.lstat()
    if (not baseline or baseline[0]!='f' or not stat.S_ISREG(info.st_mode)
            or [stat.S_IMODE(info.st_mode),info.st_uid,info.st_gid]!=baseline[1:4]
            or hashlib.sha256(path.read_bytes()).hexdigest()!=baseline[6]
            or os.listxattr(path,follow_symlinks=False)):
        raise ValueError('Locally changed package installer; nothing installed')
    previous=contract_module.KERNEL
    try:
        # This is process-local. Do not rewrite the installed validator or its
        # receipt. The original wrapper verifies the copied artifact itself.
        contract_module.KERNEL=source
        (invoke or (lambda p:runpy.run_path(str(p),run_name='__main__')))(path)
    finally:
        contract_module.KERNEL=previous


if __name__=='__main__':
    if os.geteuid()!=0:raise SystemExit('root required')
    sys.path.insert(0,'/usr/local/lib/wc-unified')
    install()

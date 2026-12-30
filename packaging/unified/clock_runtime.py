"""Shared clock payload and offline installation; no host clock operations."""
from pathlib import Path
import os,subprocess,time
HERE=Path(__file__).resolve().parent
MASK_UNITS=('systemd-timesyncd.service','fake-hwclock.service','fake-hwclock-load.service',
            'fake-hwclock-save.service','fake-hwclock-save.timer','ntp.service','ntpsec.service')
ENABLE_UNITS=('chrony.service','wc-time-restore.service','wc-time.service')


def payload(epoch=None):
    if epoch is None:epoch=int(os.environ.get('SOURCE_DATE_EPOCH',time.time()))
    files={}
    def source(name,target,mode=0o644):files[target]=((HERE/'runtime'/name).read_bytes(),mode)
    def text(target,value):files[target]=(value.encode(),0o644)
    for name in ('wc_time.py','wc_time_system.py','wc_time_consumers.py'):
        source(name,'usr/local/lib/wc-unified/'+name)
    source('wc-time','usr/local/sbin/wc-time',0o755)
    for name in ('wc-time-restore','wc-time'):
        source(name+'.service','etc/systemd/system/'+name+'.service')
    source('wc-time.chrony.conf','etc/chrony/chrony.conf')
    text('usr/share/wc-unified/time-epoch',str(epoch)+'\n')
    text('etc/systemd/system/chrony.service.d/wc-time.conf',
         '[Unit]\nRequires=wc-time-restore.service\nAfter=wc-time-restore.service\n'
         '[Service]\nEnvironmentFile=\nEnvironment="DAEMON_OPTS=-F 1 -f /etc/chrony/chrony.conf"\n'
         'ReadWritePaths=/data/time/chrony\n')
    text('etc/systemd/system/wc-identity-setup.service.d/wc-time.conf',
         '[Unit]\nRequires=wc-time-restore.service\nAfter=wc-time-restore.service\n')
    for engine in ('cfreeradius','freeradius'):
        text('etc/systemd/system/'+engine+'.service.d/wc-time.conf',
             '[Service]\nExecCondition=/usr/bin/python3 /usr/local/lib/wc-unified/wc_time_consumers.py radius-ready '+engine+'\n')
    return files


def install(root):
    root=Path(root).resolve()
    if root==Path('/') or not (root/'.wc-v2-offline-root').is_file():
        raise ValueError('Marked offline root required')
    if not (root/'usr/sbin/chronyd').is_file():
        raise ValueError('chrony is required; install the pinned Debian package first')
    for name,(contents,mode) in payload().items():
        destination=root/name;destination.parent.mkdir(parents=True,exist_ok=True)
        destination.unlink(missing_ok=True);destination.write_bytes(contents);destination.chmod(mode)
    for unit in MASK_UNITS:
        subprocess.run(['chroot',str(root),'systemctl','mask',unit],check=True)
    for unit in ENABLE_UNITS:
        subprocess.run(['chroot',str(root),'systemctl','enable',unit],check=True)

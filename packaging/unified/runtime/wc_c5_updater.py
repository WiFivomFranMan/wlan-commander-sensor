"""Persistent, explicitly started C5 USB upgrades. Never transmits RF or writes eFuses."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
import uuid
import zipfile

import wc_c5
import wc_c5_firmware
import wc_c5_sdr
import wc_resources

ROOT=Path('/data/wlan-commander/c5-upgrades')
TOOLS=Path('/usr/lib/wc-c5-openocd')
TOOL_DOWNLOADS=Path('/usr/share/wc-c5-tools')
TOOL_SHA256='f1b87d408adf6f2eb08a2b067ff7de38310829cc952c0f5d1d09920b0200a6e4'
SERIAL_PYTHON=Path('/opt/wc-c5-esptool/bin/python')
FLASH_BYTES=8388608
CHUNK=65536
TERMINAL={'complete','failed','interrupted','restored'}
APPS=((0x10000,0x1f0000),(0x1f0000,0x3d0000)) # app0 and app1 of our partition table


class NewerFirmware(ValueError):
    """The board has a newer version than this sensor carries, and nobody asked for the older one."""


def numbers(version):
    """2026.12.23 or 2027.1.0 to compare with, or None. What follows a plus sign only names the source."""
    match=re.fullmatch(r'(20[0-9]{2})\.([0-9]{1,2})\.([0-9]{1,3})(?:\+[0-9A-Za-z.]{1,40})?',version) if isinstance(version,str) else None
    return tuple(map(int,match.groups())) if match else None


def version_in_flash(image):
    """The version of our firmware in a full backup, or None: for a board that did not answer, as one in download mode."""
    found=[]
    with Path(image).open('rb') as stream:
        for start,end in APPS:
            stream.seek(start);data=stream.read(end-start)
            if data[:1]==b'\xe9' and b'WLCINFO {' in data:
                found+=[text.decode() for text in re.findall(rb'(?<![0-9.])20[0-9]{2}\.[0-9]{1,2}\.[0-9]{1,3}(?![0-9.])',data)]
    return max(found,key=numbers,default=None)


def refuse_older(installed,manifest,state):
    """Restoring a saved backup is the owner's own request and is not asked here."""
    have,ours=numbers(installed),numbers(manifest.get('version'))
    if state.get('restore_from') or have is None or (ours and have<=ours) or state.get('replace_newer')==installed:return
    raise NewerFirmware(f"This board has the newer version {installed}. This sensor carries {manifest.get('version') or 'an older one'}, so nothing was written. To put the older version on it, choose that under ESP32 firmware and start again")


def digest(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def identifier(value):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{32}',value):raise ValueError('Invalid firmware job identifier')
    return value


def directory(value):return ROOT/identifier(value)


def atomic(path,value):
    temp=path.with_name(path.name+'.tmp')
    with temp.open('w') as stream:
        os.fchmod(stream.fileno(),0o600);json.dump(value,stream,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    os.replace(temp,path)
    fd=os.open(path.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def load(value):return json.loads((directory(value)/'state.json').read_text())


def save(value,**changes):
    state=load(value);state.update(changes,updated=time.time());atomic(directory(value)/'state.json',state);return state


def unit(value):return 'wc-c5-upgrade@'+identifier(value)+'.service'


def tool_verify():
    manifest=json.loads((TOOLS/'installed-manifest.json').read_text())
    if manifest.get('archive_sha256')!=TOOL_SHA256 or not manifest.get('files'):raise ValueError('C5 updater tool manifest differs')
    for name,expected in manifest['files'].items():
        p=TOOLS/name
        if p.is_symlink() or not p.resolve().is_relative_to(TOOLS.resolve()) or digest(p)!=expected:raise ValueError('C5 updater tool hash differs')
    if not SERIAL_PYTHON.is_file():raise OSError('The serial updater is not installed')
    return TOOLS/'openocd-esp32'


def public(state):
    # Secrets for broker attachment stay in request.json, never in state or HTTP.
    return {k:v for k,v in state.items() if k!='owner'}


def listing():
    jobs=[]
    if ROOT.exists():
        for path in ROOT.iterdir():
            if not re.fullmatch('[0-9a-f]{32}',path.name) or path.is_symlink():continue
            try:
                state=load(path.name)
                if state['state'] not in TERMINAL and time.time()-state['updated']>20:
                    result=subprocess.run(['systemctl','is-active',unit(path.name)],capture_output=True,text=True,timeout=5)
                    if result.stdout.strip() not in ('active','activating'):
                        state=save(path.name,state='interrupted',phase='Update interrupted',active=False,error='The Pi restarted or the updater stopped. The saved backup is retained; restore it before retrying if writing had begun.')
                jobs.append(public(state))
            except (OSError,ValueError,KeyError):continue
    try:
        manifest=wc_c5_firmware.verify();tool_verify()
        ready=True;error=None
    except (OSError,ValueError,KeyError,zipfile.BadZipFile) as exc:
        manifest={};ready=False;error='C5 updater package is unavailable or damaged'
    return {'ready':ready,'error':error,'firmware':{k:manifest.get(k) for k in ('firmware','version','app_sha256','generator_lease_protocol','rf_approval_protocol')},'jobs':sorted(jobs,key=lambda v:v['created'],reverse=True)[:20]}


@contextmanager
def start_lock():
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid!=os.getuid() or ROOT.stat().st_mode&0o077:raise ValueError('Unsafe firmware job storage')
    with (ROOT/'.start.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);yield


def start(owner,board,request_id,confirm_board,expected_sha256,restore_from=None,replace_newer=None):
    board=wc_c5.board_id(board)
    if confirm_board!=board:raise ValueError('Confirm the exact board selected for this update')
    if not isinstance(owner,str) or not re.fullmatch('[0-9a-f]{64}',owner):raise PermissionError('Device owner sign-in required')
    if not isinstance(request_id,str) or not re.fullmatch('[a-zA-Z0-9_-]{1,64}',request_id):raise ValueError('Invalid update request identifier')
    if not isinstance(expected_sha256,str) or not re.fullmatch('[0-9a-f]{64}',expected_sha256):raise ValueError('Invalid firmware hash')
    if replace_newer is not None and numbers(replace_newer) is None:raise ValueError('Name the version on the board that the older one may replace')
    with start_lock():
        current=listing()
        # Repeated Start is idempotent, even when the board is temporarily absent.
        for state in current['jobs']:
            private=load(state['id'])
            if private['owner']==owner and private['request_id']==request_id:
                if private['board']!=board or private['expected_sha256']!=expected_sha256 or private.get('restore_from')!=restore_from or private.get('replace_newer')!=replace_newer:raise ValueError('Request identifier was used for another update')
                return state
        if not current['ready']:raise OSError(current['error'])
        if any(s['active'] for s in current['jobs']):raise wc_resources.BusyError('Another ESP32 firmware update is running')
        if restore_from:
            old=load(restore_from)
            if old['board']!=board or old.get('backup_sha256')!=expected_sha256:raise ValueError('Backup does not belong to this board')
            verified_backup(directory(restore_from),expected_sha256)
        elif current['firmware']['app_sha256']!=expected_sha256:raise ValueError('Firmware changed; reload its details before starting')
        if not restore_from:
            last=next((s for s in current['jobs'] if s['board']==board),None)
            if last and last['state'] in ('failed','interrupted') and last['writes_started'] and not last['idle_restored']:
                raise wc_resources.BusyError('Restore the saved backup from the interrupted update before starting another upgrade')
        boards=[b for b in wc_c5_sdr.enumerate_boards() if b['serial']==board]
        if len(boards)!=1:raise ValueError('Connect the selected board through its native USB data port')
        value=uuid.uuid4().hex
        lease=wc_resources.call({'op':'acquire','resources':['maintenance',wc_c5.resource(board)],'owner':'ESP32-C5 firmware update','job':value})
        path=directory(value)
        state=dict(id=value,owner=owner,board=board,request_id=request_id,expected_sha256=expected_sha256,restore_from=restore_from,replace_newer=replace_newer,created=time.time(),updated=time.time(),state='queued',phase='Waiting for updater',active=True,percent=0,backup_sha256=None,backup_verified=False,writes_started=False,idle_restored=False,error=None)
        try:
            path.mkdir(mode=0o700)
            atomic(path/'state.json',state);atomic(path/'request.json',{'token':lease['token']})
            try:subprocess.run(['systemctl','start',unit(value)],check=True,capture_output=True,timeout=15)
            except subprocess.SubprocessError as error:raise OSError('Could not start the Pi updater service') from error
        except BaseException:
            if (path/'state.json').exists():save(value,state='failed',phase='Could not start updater',active=False,error='Could not start the Pi updater service')
            wc_resources.call({'op':'release','token':lease['token']});raise
        return public(load(value))


def verified_backup(path,expected):
    for name in ('backup-1.bin','backup-2.bin'):
        p=path/name
        if p.is_symlink() or p.stat().st_size!=FLASH_BYTES or digest(p)!=expected:raise ValueError('Full verified backup is unavailable or damaged')
    return path/'backup-1.bin'


def backup_download(value):
    state=load(value)
    if not state.get('backup_verified'):raise ValueError('The backup is not yet verified')
    return verified_backup(directory(value),state['backup_sha256'])


class JTAG:
    def __init__(self,value):self.value=identifier(value);self.path=directory(value);self.board=wc_c5.board_id(load(value)['board'])

    def run(self,name,commands,timeout=300):
        if not re.fullmatch('[a-z0-9-]+',name):raise ValueError('Invalid updater step')
        script=self.path/(name+'.tcl');script.write_text('\n'.join(commands)+'\n')
        with (self.path/(name+'.log')).open('w') as log:
            child=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'tool',self.value,name],stdout=log,stderr=subprocess.STDOUT)
            try:result=child.wait(timeout=timeout)
            except BaseException:
                child.kill();child.wait();raise
        if result:raise OSError('USB JTAG step failed: '+name+'; check USB data connection and board power')
        return (self.path/(name+'.log')).read_text()

    def identity(self):
        text=self.run('identity',['init','reset halt','flash probe 0',
            'set wc_a [read_memory 0x600b4834 32 2]',
            'set wc_b [read_memory 0x600b4844 32 3]',
            'echo [format "WC_ID %08x %08x %08x %08x %08x" [lindex $wc_a 0] [lindex $wc_a 1] [lindex $wc_b 0] [lindex $wc_b 1] [lindex $wc_b 2]]',
            'echo "WC_BANK [flash banks]"','shutdown'],timeout=45)
        match=re.search(r'^WC_ID ([0-9a-f]{8}) ([0-9a-f]{8}) ([0-9a-f]{8}) ([0-9a-f]{8}) ([0-9a-f]{8})$',text,re.M)
        if not match:raise ValueError('Hardware identity/security reads were not confirmed')
        crypt,secure,low,high,revision=[int(v,16) for v in match.groups()]
        mac=':'.join(f'{b:02x}' for b in struct.pack('>II',high,low)[2:])
        if mac!=self.board:raise ValueError('Selected USB serial and hardware MAC differ; no firmware was written')
        # Refuse any encryption fuse count, even when its parity currently disables it.
        if crypt&(0x7<<16) or secure&(1<<25):raise PermissionError('Secure boot or flash encryption is configured; this board cannot use the development updater')
        # Qualified C5 package 0, revision 1.0, 8 MiB only. Never infer flash size from firmware.
        if ((revision>>26)&7)!=0 or ((revision>>4)&3)!=1 or (revision&15)!=0:raise ValueError('This C5 hardware revision is not qualified for the bundled firmware')
        bank=re.search(r'^WC_BANK (.*)$',text,re.M)
        if not bank or 'esp32c5' not in bank[1].lower() or not re.search(r'\bsize\s+(?:8388608|0x0*800000)\b',bank[1]):raise ValueError('An ESP32-C5 with exactly 8 MiB flash is required')
        return {'board':mac,'chip':'esp32c5','revision':'1.0','flash_bytes':FLASH_BYTES,'secure_boot':False,'flash_encryption':False}

    def read(self,name,offset,size):
        chunks=self.path/(name+'-chunks');chunks.mkdir()
        commands=['init','reset halt'];paths=[]
        for i,relative in enumerate(range(0,size,CHUNK)):
            p=chunks/f'{i:03d}.bin';count=min(CHUNK,size-relative);paths.append((p,count))
            commands.append(f'flash read_bank 0 {{{p}}} {offset+relative} {count}')
        self.run(name,commands+['shutdown'],timeout=500)
        target=self.path/(name+'.bin')
        with target.open('xb') as stream:
            for p,count in paths:
                if p.stat().st_size!=count:raise ValueError('Incomplete flash readback')
                stream.write(p.read_bytes())
            stream.flush();os.fsync(stream.fileno())
        shutil.rmtree(chunks)
        return target

    def program(self,regions):
        commands=[]
        for path,offset in regions:
            # force is needed for OpenOCD's partition/data image format detection;
            # security and physical identity have already been checked independently.
            commands.append(f'program_esp {{{path}}} {offset} verify compress no_clock_boost'+(' force' if offset in (0,32768,57344) else ''))
        text=self.run('program',commands+['shutdown'],timeout=500)
        if text.count('** Verify OK **')+text.count('** Existing flash content matches **')!=len(regions):raise ValueError('Programming did not verify every firmware region')

    def boot(self):
        # SDK-pinned C5 RTC watchdog reset: no flash or eFuse register writes.
        # Clear loader()'s forced download request first or the board returns to it.
        self.run('boot',['init','halt','mww 0x600b1034 0','mww 0x600b1c18 0x50d83aa1','mww 0x600b1c04 2000','mww 0x600b1c00 0xd0000102','mww 0x600b1c18 0','resume','shutdown'],timeout=35)

    def loader(self):
        # All-in-one firmware before 2026.12.23 leaves UART0's clock off and the ROM
        # loader waits for that UART forever, so it never answers over USB. Request
        # the loader (LP_AON_SYS_CFG), reset, then turn the clock on
        # (PCR_UART0_SCLK_CONF). Volatile registers only: no flash or eFuse writes.
        self.run('loader-reset',['init','halt','mww 0x600b1034 0x20000000','catch {mww 0x600b1034 0xa0000000}','shutdown'],timeout=35)
        time.sleep(.5)
        self.run('loader-clock',['init','halt','mww 0x60096004 0x00400000','resume','shutdown'],timeout=35)


class BootloaderUnavailable(OSError):
    pass


class Serial:
    def __init__(self,value):
        self.value=identifier(value);self.path=directory(value);self.board=wc_c5.board_id(load(value)['board']);self.connected=False

    def run(self,name,args,before='no-reset',no_stub=False,timeout=300,progress=None):
        if not re.fullmatch('[a-z0-9-]+',name):raise ValueError('Invalid updater step')
        atomic(self.path/(name+'.serial.json'),{'args':args,'before':before,'no_stub':no_stub})
        with (self.path/(name+'.log')).open('w') as log:
            child=subprocess.Popen([str(SERIAL_PYTHON),str(Path(__file__).resolve()),'serial-tool',self.value,name],stdout=log,stderr=subprocess.STDOUT)
            deadline=time.monotonic()+timeout
            try:
                while child.poll() is None:
                    if time.monotonic()>deadline:raise TimeoutError('Serial updater timed out during '+name)
                    if progress:
                        target,total,base,span=progress
                        done=min(total,target.stat().st_size) if target.exists() else 0
                        save(self.value,percent=base+int(span*done/total),bytes_done=done,bytes_total=total)
                    time.sleep(.25)
                if child.returncode:raise OSError('Serial updater failed during '+name)
            except BaseException:
                child.kill();child.wait();raise
        return (self.path/(name+'.log')).read_text()

    def debug_entry(self):
        try:
            JTAG(self.value).loader()
            return self.run('mac-debug-entry',['read-mac'],no_stub=True,timeout=15)
        except (OSError,TimeoutError,subprocess.TimeoutExpired) as error:
            raise BootloaderUnavailable('Automatic bootloader entry failed. Hold BOOT on the ESP32, press and release RESET, release BOOT, then retry this update. No firmware was written.') from error

    def identity(self):
        if not self.connected:
            try:text=self.run('mac-noreset',['read-mac'],no_stub=True,timeout=12)
            except (OSError,TimeoutError):
                try:text=self.run('mac-usb-reset',['read-mac'],before='usb-reset',no_stub=True,timeout=15)
                except (OSError,TimeoutError):text=self.debug_entry()
            self.connected=True
        else:text=self.run('mac-recheck',['read-mac'],no_stub=True,timeout=12)
        if not re.search(r'^Chip type:\s*ESP32-C5 \(revision v1\.0\)\s*$',text,re.M):raise ValueError('This C5 hardware revision is not qualified for the bundled firmware')
        if not re.search(r'MAC:\s*'+re.escape(self.board)+r'\b',text,re.I):raise ValueError('Selected USB serial and hardware MAC differ; no firmware was written')
        security=self.run('security-info',['get-security-info'],no_stub=True,timeout=12)
        if (not re.search(r'^Chip ID:\s*23\s*$',security,re.M)
            or not re.search(r'^Secure Boot:\s*Disabled\s*$',security,re.M)
            or not re.search(r'^Flash Encryption:\s*Disabled\s*$',security,re.M)
            or not re.search(r'\(SPI_BOOT_CRYPT_CNT\):\s*0x0+\s*$',security,re.M)):
            raise PermissionError('C5 security identity is not confirmed, or secure boot/flash encryption is configured')
        flash=self.run('flash-id',['flash-id'],timeout=12)
        if not re.search(r'Detected flash size:\s*8 ?MB\b',flash):raise ValueError('An ESP32-C5 with exactly 8 MiB flash is required')
        return {'board':self.board,'chip':'esp32c5','revision':'1.0','flash_bytes':FLASH_BYTES,'secure_boot':False,'flash_encryption':False,'transport':'serial'}

    def read(self,name,offset,size):
        target=self.path/(name+'.bin');assert not target.exists()
        self.run(name,['read-flash',str(offset),str(size),str(target)],timeout=300)
        return target

    def program(self,regions):
        args=['write-flash','--flash-mode','keep','--flash-size','keep','--flash-freq','keep']
        for path,offset in regions:args.extend([str(offset),str(path)])
        self.run('program',args,timeout=300)

    def boot(self):
        # Hardware watchdog boot remains available if a serial transfer failed.
        JTAG(self.value).boot()


def idle_serial_open(esptool):
    # Keep modem lines idle when opening native USB. The explicit --before
    # option remains the only step permitted to request a bootloader reset.
    # Linux raises DTR and RTS on every open and pyserial lowers DTR first. RTS
    # alone resets a C5 out of download mode, so lower RTS first instead.
    serial=esptool.loader.serial;original=serial.serial_for_url
    def opener(port,opened):
        def open_idle():
            port._update_dtr_state=port._update_rts_state=lambda:None
            try:opened()
            finally:del port._update_dtr_state,port._update_rts_state
            port._update_rts_state();port._update_dtr_state()
        return open_idle
    def factory(*args,**kwargs):
        port=original(*args,**kwargs)
        if kwargs.get('do_not_open') and not port.is_open:
            port.dtr=False;port.rts=False;port.open=opener(port,port.open)
        return port
    serial.serial_for_url=factory


def normalize_jedec(esptool):
    # RDID requests exactly 24 bits. Discard the unused high byte of the SPI
    # data register before esptool maps the JEDEC capacity byte to a size.
    loader=esptool.loader.ESPLoader;original=loader.flash_id
    def flash_id(chip,cache=True):
        raw=original(chip,cache=cache)
        if raw & 0xff000000:print(f'WC_JEDEC raw={raw:08x} id={raw & 0xffffff:06x}',flush=True)
        return raw & 0xffffff
    loader.flash_id=flash_id


def serial_tool(value,name):
    tool_verify();state=load(value);board=wc_c5.board_id(state['board'])
    if not re.fullmatch('[a-z0-9-]+',name):raise ValueError('Invalid updater step')
    spec=json.loads((directory(value)/(name+'.serial.json')).read_text());args=spec['args']
    if (not isinstance(args,list) or not args or args[0] not in ('read-mac','get-security-info','flash-id','read-flash','write-flash')
        or spec['before'] not in ('no-reset','usb-reset') or type(spec['no_stub']) is not bool):raise ValueError('Invalid serial updater command')
    if args[0]=='write-flash' and not state['writes_started']:raise PermissionError('Verified backups are required before writing')
    token=json.loads((directory(value)/'request.json').read_text())['token']
    wc_resources.call({'op':'guard','token':token,'resources':['maintenance',wc_c5.resource(board)]})
    import esptool
    if esptool.__version__!='5.3.1':raise ValueError('Pinned serial programmer version differs')
    normalize_jedec(esptool);idle_serial_open(esptool)
    if args[0]=='read-flash':
        # A 2 KiB read packet avoids the C5 native USB stall seen with 4 KiB.
        # This is a read-only process; write/erase commands keep their geometry.
        esptool.loader.ESPLoader.FLASH_SECTOR_SIZE=2048
        from esptool.logger import log
        original=log.progress_bar;base=state['percent'];span=24 if name=='backup-1' else 19 if name=='backup-2' else 2
        last=[-1,0.0]
        def progress(*pos,**kw):
            done,total=kw['cur_iter'],kw['total_iters'];percent=base+int(span*done/total)
            # state.json is fsynced with its directory; refresh progress at most every 10 s.
            if percent!=last[0] and time.monotonic()-last[1]>=10:
                save(value,percent=percent,bytes_done=done,bytes_total=total);last[:]=[percent,time.monotonic()]
            return original(*pos,**kw)
        log.progress_bar=progress
    port='/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_'+board.upper()+'-if00'
    command=['--chip','esp32c5','--port',port,'--connect-attempts','1','--before',spec['before'],'--after','no-reset-stub']
    if spec['no_stub']:command.append('--no-stub')
    esptool.main(command+args)


def tool(value,name):
    root=tool_verify();state=load(value);board=wc_c5.board_id(state['board'])
    if not re.fullmatch('[a-z0-9-]+',name):raise ValueError('Invalid updater step')
    token=json.loads((directory(value)/'request.json').read_text())['token']
    wc_resources.call({'op':'guard','token':token,'resources':['maintenance',wc_c5.resource(board)]})
    args=[str(root/'bin/openocd'),'-s',str(root/'share/openocd/scripts'),'-f','board/esp32c5-builtin.cfg','-c','adapter serial '+board.upper(),'-c','adapter speed '+('1000' if name in ('identity','program','boot','loader-reset','loader-clock') else '6000'),'-c','gdb port disabled','-c','tcl port disabled','-c','telnet port disabled','-f',str(directory(value)/(name+'.tcl'))]
    os.execv(args[0],args)


@contextmanager
def board_lock(board):
    # An already-started read-only inventory snapshot can take up to six seconds.
    # The broker reservation stops fresh snapshots; let the current one drain.
    deadline=time.monotonic()+10
    while True:
        guard=wc_c5.locks([board])
        try:guard.__enter__();break
        except wc_resources.BusyError:
            if time.monotonic()>=deadline:raise
            time.sleep(.25)
    try:yield
    finally:guard.__exit__(None,None,None)


def run_upgrade(value,backend=None):
    value=identifier(value);path=directory(value);state=load(value)
    if state['state']!='queued':raise ValueError('This job has already run; create a new explicit request')
    token=json.loads((path/'request.json').read_text())['token'];attached=False;jtag=backend or Serial(value);touched=False
    try:
        wc_resources.call({'op':'attach','token':token});attached=True
        with board_lock(state['board']):
            try:
                save(value,state='running',phase='Checking firmware and board',percent=3)
                manifest=wc_c5_firmware.verify();tool_verify()
                if not state.get('restore_from') and manifest['app_sha256']!=state['expected_sha256']:raise ValueError('Firmware package changed before the updater started')
                matches=[b for b in wc_c5_sdr.enumerate_boards() if b['serial']==state['board']]
                if len(matches)!=1:raise ValueError('Selected board is no longer connected')
                # Respect firmware capture/FTM modes if a running image can report them.
                port=None
                try:
                    port=wc_c5_sdr.USB(matches[0]['port'])
                    try:info=port.identity()
                    except (OSError,TimeoutError,wc_c5_sdr.ProtocolError):info=None
                    if info and (info.get('board','').lower()!=state['board'] or info.get('mode')!='sniffer' or info.get('run') or info.get('ftm')):raise wc_resources.BusyError('Stop capture, spectrum or RF activity on this board first')
                    port.close();port=None
                    installed=(info or {}).get('version')
                    save(value,board_version=installed);refuse_older(installed,manifest,state)
                    touched=True;identity=jtag.identity();save(value,hardware=identity)
                    if shutil.disk_usage(path).free<5*FLASH_BYTES:raise OSError('At least 40 MiB of free storage is required for this update')
                    for n,percent in [(1,10),(2,35)]:
                        save(value,phase=f'Saving complete backup {n} of 2',percent=percent)
                        p=jtag.read(f'backup-{n}',0,FLASH_BYTES)
                        if p.stat().st_size!=FLASH_BYTES:raise ValueError('Incomplete full-board backup')
                    expected=digest(path/'backup-1.bin');verified_backup(path,expected)
                    if numbers(installed) is None:installed=version_in_flash(path/'backup-1.bin')
                    save(value,backup_sha256=expected,backup_verified=True,board_version=installed,phase='Backup verified',percent=55)
                    refuse_older(installed,manifest,state)
                    if state.get('restore_from'):
                        original=load(state['restore_from'])
                        if original['board']!=state['board'] or original.get('backup_sha256')!=state['expected_sha256']:raise ValueError('Recovery backup identity differs')
                        image=verified_backup(directory(state['restore_from']),state['expected_sha256'])
                        regions=[(image,0,FLASH_BYTES,state['expected_sha256'])]
                    else:
                        regions=[]
                        with zipfile.ZipFile(wc_c5_firmware.download('image')) as archive:
                            for i,row in enumerate(manifest['regions']):
                                p=path/f'region-{i}.bin';data=archive.read(row['file'])
                                if len(data)!=row['bytes'] or hashlib.sha256(data).hexdigest()!=row['sha256']:raise ValueError('Firmware region differs')
                                # Both executable ESP images must explicitly target C5 (image chip ID 23).
                                if row['offset'] in (8192,65536) and (data[0]!=0xe9 or int.from_bytes(data[12:14],'little')!=23):raise ValueError('Executable firmware is not an ESP32-C5 image')
                                p.write_bytes(data);regions.append((p,row['offset'],row['bytes'],row['sha256']))
                    # Recheck hardware identity immediately before the first write.
                    jtag.identity();verified_backup(path,expected)
                    save(value,phase='Writing firmware — keep power connected',percent=60,writes_started=True)
                    jtag.program([(p,offset) for p,offset,_,_ in regions])
                    save(value,phase='Verifying flash readback',percent=80)
                    receipts=[]
                    for i,(_,offset,size,sha) in enumerate(regions):
                        read=jtag.read(f'verify-{i}',offset,size)
                        if read.stat().st_size!=size or digest(read)!=sha:raise ValueError('Flashed firmware does not match its expected SHA-256')
                        receipts.append({'offset':offset,'bytes':size,'sha256':sha,'verified':True})
                    save(value,regions=receipts,phase='Restarting board',percent=95)
                finally:
                    if port is not None:port.close()
                jtag.boot()
                board=wc_c5.Board(state['board'])
                try:
                    info=board.reconnect(None);board.idle()
                    if not state.get('restore_from') and (info.get('firmware')!='airhorn-dev' or info.get('generator_lease')!=2 or info.get('rf_approval')!=1):raise ValueError('New RF-capable firmware did not return in idle mode')
                finally:board.close()
                save(value,state='complete',active=False,phase='Backup restored' if state.get('restore_from') else 'Firmware updated',percent=100,idle_restored=True,boot_info=info)
            except Exception as error:
                idle=False
                if touched and (load(value)['writes_started'] or isinstance(error,NewerFirmware) or not isinstance(jtag,Serial) or not jtag.connected):
                    try:
                        jtag.boot();board=wc_c5.Board(state['board'])
                        try:board.reconnect(None);board.idle();idle=True
                        finally:board.close()
                    except Exception:pass
                save(value,state='failed',phase='Nothing was written' if isinstance(error,NewerFirmware) else 'Update failed',active=False,error=str(error)[:320],touched=touched,idle_restored=idle,bootloader_ready=not isinstance(error,NewerFirmware) and isinstance(jtag,Serial) and jtag.connected and not load(value)['writes_started'])
                raise
    except Exception as error:
        if load(value)['active']:save(value,state='failed',phase='Update failed',active=False,error=str(error)[:320])
        raise
    finally:
        if attached:wc_resources.call({'op':'finish','token':token})
        else:wc_resources.call({'op':'release','token':token})

if __name__=='__main__':
    os.umask(0o077)
    if len(sys.argv)==3 and sys.argv[1]=='worker':run_upgrade(sys.argv[2])
    elif len(sys.argv)==4 and sys.argv[1]=='tool':tool(sys.argv[2],sys.argv[3])
    elif len(sys.argv)==4 and sys.argv[1]=='serial-tool':serial_tool(sys.argv[2],sys.argv[3])
    else:raise SystemExit('Usage: wc_c5_updater.py worker JOB | tool JOB STEP')

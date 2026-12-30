#!/usr/bin/env python3
"""Prepare an explicitly selected panel. Browser processes never run as root."""
from pathlib import Path
import grp, hashlib, json, os, pwd, re, secrets, socket, subprocess, time
import wc_display as display
from wc_identity import atomic
from wc_display_profiles import PI, SLATE, profile as panel_profile
import wc_slate7pro

RUN = display.RUNTIME
CERT = Path('/data/identity/tls/live/cert.pem')

PUBLISHED={}

def publish(name, value):
    # The 1 s loop republishes the same few files; nothing reads their mtime,
    # so an unchanged value is not rewritten (each write was a temp file, an
    # fsync, a rename and a group lookup).
    text=value.decode('ascii') if isinstance(value,bytes) else value
    if PUBLISHED.get(name)==text and (RUN/name).exists():return
    atomic(RUN/name, text, 0o640, gid=grp.getgrnam('wc-panel').gr_gid)
    PUBLISHED[name]=text

def selected():
    value=display.settings()
    if not value or not value['enabled'] or not display.supported():return None
    if value['serial']!=display.serial() or value['variant']!=display.variant():raise ValueError('Panel selection belongs to another board')
    dt=Path('/proc/device-tree')
    if (dt/'wc,display-profile').read_bytes()!=(value['profile']+'\0').encode():
        raise ValueError('Panel boot profile differs from saved selection; restart required')
    if value['profile']==SLATE:return value
    if int.from_bytes((dt/'wc,display-orientation').read_bytes(),'big')!=value['orientation']:
        raise ValueError('Panel boot profile differs from saved selection; restart required')
    refresh=int.from_bytes((Path('/sys/bus/spi/devices/spi0.0/of_node')/'fps').read_bytes(),'big')
    if refresh!=value.get('refresh_hz',30):raise ValueError('Panel refresh differs from saved selection; restart required')
    return value

def bind_panel(value=None):
    if value and value['profile']==SLATE:
        from wc_panel_io import Framebuffer
        fb=Framebuffer(SLATE)
        try:
            import fcntl,struct
            data=bytearray(160);fcntl.ioctl(fb.fd,0x4600,data,True)
            # Linux UAPI fb_var_screeninfo: vmode is at 132, rotate at 136.
            struct.pack_into('I',data,136,90 if value['orientation']==0 else 270)
            fcntl.ioctl(fb.fd,0x4601,data)
        finally:fb.close()
        wc_slate7pro.backlight(value.get('brightness',95))
        return
    spi=Path('/sys/bus/spi/devices/spi0.0')
    if b'ilitek,ili9486\0' not in (spi/'of_node/compatible').read_bytes():raise ValueError('Unexpected SPI display')
    subprocess.run(['/usr/sbin/modprobe','fb_ili9486'],check=True)
    driver=spi/'driver'
    if driver.exists() and driver.resolve().name!='fb_ili9486':
        (driver/'unbind').write_text('spi0.0')
    (spi/'driver_override').write_text('fb_ili9486')
    if not driver.exists():(Path('/sys/bus/spi/drivers/fb_ili9486/bind')).write_text('spi0.0')
    for _ in range(50):
        if Path('/sys/class/graphics/fb0/name').exists() and Path('/sys/class/graphics/fb0/name').read_text().strip()=='fb_ili9486':return
        time.sleep(.1)
    raise ValueError('Panel framebuffer did not appear')

def calibrate(value):
    from PIL import Image, ImageDraw, ImageFont
    from wc_panel_io import Framebuffer, Touch
    from wc_touch_calibration import calibrate as fit
    panel=panel_profile(value['profile']);width,height=panel['size']
    framebuffer=Framebuffer(value['profile']);touch=Touch(value['profile'])
    targets=[(30,30),(width-31,30),(width-31,height-31),(30,height-31),(width//2,height//2)]
    font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',18)
    try:
        while True:
            contacts=[]
            for index,target in enumerate(targets):
                image=Image.new('RGB',(width,height),'#102334');draw=ImageDraw.Draw(image)
                draw.text((width//2-80,height//2-55),'Touch calibration',font=font,fill='white')
                draw.text((width//2-115,height//2-25),f'Tap and release target {index+1} of 5',font=font,fill='white')
                x,y=target;draw.ellipse((x-15,y-15,x+15,y+15),outline='#6de9e2',width=3)
                draw.line((x-22,y,x+22,y),fill='white',width=2);draw.line((x,y-22,x,y+22),fill='white',width=2)
                framebuffer.draw(image)
                contact=None
                while contact is None:contact=touch.next_contact(60)
                contacts.append(contact)
            canonical=targets if value['orientation']==0 else [(width-1-x,height-1-y) for x,y in targets]
            data=dict(profile=value['profile'],serial=value['serial'],framebuffer=dict(name=panel['framebuffer'],width=width,height=height),
                      axes={a:dict(minimum=0,maximum=m) for a,m in zip(('x','y'),panel['axes'])},contacts=contacts,targets=canonical)
            try:
                result=display.validate_calibration(fit(data,[1,2,3,4,5]),value['serial'],value['profile'])
                atomic(display.CALIBRATION,json.dumps(result,indent=2)+'\n')
                display.RECALIBRATE.unlink(missing_ok=True)
                return result
            except (ValueError,AssertionError):
                draw=ImageDraw.Draw(image);draw.rectangle((20,50,width-20,height-20),fill='#102334')
                draw.text((25,height//2),'Repeat the five taps.',font=font,fill='white')
                framebuffer.draw(image);time.sleep(2)
    finally:touch.close();framebuffer.close()

BASIC_SECONDS = 10

def cert_stamp():
    # Renewal replaces the file (new inode) or rewrites it (new mtime/size).
    try:
        st=CERT.stat()
    except OSError:
        return None
    return (st.st_ino,st.st_mtime_ns,st.st_size,st.st_ctime_ns)

class Every:
    """fn(), called again only once `seconds` have passed (monotonic)."""
    def __init__(self,fn,seconds,clock=time.monotonic):self.fn=fn;self.seconds=seconds;self.clock=clock;self.at=None;self.value=None
    def get(self):
        if self.at is None or self.clock()-self.at>=self.seconds:
            self.value=self.fn();self.at=self.clock()
        return self.value

def units_active():
    # One call: exits 0 only when every named unit is active.
    return subprocess.call(['/usr/bin/systemctl','is-active','--quiet','wc-kiosk.service','wc-panel-xorg.service'])==0

class Certificate:
    """cert_info(), parsed again only when the certificate file changes."""
    def __init__(self):self.stamp=None;self.value=None
    def read(self):
        stamp=cert_stamp()
        if stamp is None or stamp!=self.stamp or self.value is None:
            self.value=cert_info();self.stamp=stamp
        return self.value

def cert_info():
    # Publish the leaf only; never expose the identity key or a private CA.
    pem=subprocess.check_output(['/usr/bin/openssl','x509','-in',str(CERT),'-outform','PEM'])
    san=subprocess.check_output(['/usr/bin/openssl','x509','-in',str(CERT),'-noout','-ext','subjectAltName'],text=True)
    names=re.findall(r'DNS:([A-Za-z0-9.-]+)',san)
    names=[n for n in names if len(n)<=253 and all(re.fullmatch('[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?',part) for part in n.split('.'))]
    if not names:raise ValueError('Device certificate needs a valid DNS SAN for local HTTPS')
    return pem,names[0],hashlib.sha256(pem).hexdigest()

def basic():
    addresses=[]
    try:
        interfaces=json.loads(subprocess.check_output(['/usr/sbin/ip','-j','address','show'],timeout=3))
        addresses=[a['local'] for i in interfaces for a in i.get('addr_info',[]) if a.get('family')=='inet' and a.get('scope')=='global']
    except (OSError,ValueError,subprocess.SubprocessError):pass
    return dict(hostname=socket.gethostname(),addresses=addresses,uptime_seconds=int(float(Path('/proc/uptime').read_text().split()[0])))

def main():
    value=selected()
    if value is None:
        if display.current_panel()['profile']==SLATE and wc_slate7pro.installed():
            wc_slate7pro.backlight(95,True)
        return
    RUN.mkdir(mode=0o750,exist_ok=True);RUN.chmod(0o750);os.chown(RUN,0,grp.getgrnam('wc-panel').gr_gid)
    downloads=Path('/data/console-downloads')
    if downloads.is_symlink() or downloads.exists() and not downloads.is_dir():raise ValueError('Invalid console downloads directory')
    downloads.mkdir(mode=0o700,exist_ok=True);downloads.chmod(0o700)
    account=pwd.getpwnam('wc-panel');os.chown(downloads,account.pw_uid,account.pw_gid)
    panel=panel_profile(value['profile']);width,height=panel['size']
    state=dict(enabled=True,orientation=value['orientation'],refresh_hz=value.get('refresh_hz',30),ready=False)
    publish('state.json',json.dumps(state))
    # A helper restart must not replace the live X server's authentication
    # cookie underneath its clients or run calibration over an active desktop.
    subprocess.run(['/usr/bin/systemctl','stop','wc-kiosk.service','wc-panel-xorg.service'],check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    bind_panel(value)
    try:calibration=display.calibration(value['serial'])
    except (OSError,ValueError):calibration=None
    if calibration is None:calibration=calibrate(value)
    matrix=' '.join(format(v,'.12g') for v in display.matrix(calibration,value['orientation']))
    config='''Section "ServerFlags"
 Option "AutoAddGPU" "false"
 Option "DontVTSwitch" "true"
 Option "DontZap" "true"
EndSection
Section "Device"
 Identifier "Panel"
 Driver "fbdev"
 Option "fbdev" "/dev/fb0"
EndSection
Section "Screen"
 Identifier "Panel screen"
 Device "Panel"
 DefaultDepth 16
 SubSection "Display"
  Depth 16
  Virtual 480 320
 EndSubSection
EndSection
Section "InputClass"
 Identifier "CUQI calibrated touch"
 MatchProduct "ADS7846 Touchscreen"
 MatchDevicePath "/dev/input/event*"
 Driver "libinput"
 Option "CalibrationMatrix" "MATRIX"
EndSection
'''.replace('MATRIX',matrix).replace('Virtual 480 320',f'Virtual {width} {height}').replace('ADS7846 Touchscreen',panel['touch'])
    publish('xorg.conf',config)
    auth=RUN/'Xauthority';auth.unlink(missing_ok=True)
    subprocess.run(['/usr/bin/xauth','-f',str(auth),'add',':7','MIT-MAGIC-COOKIE-1',secrets.token_hex(16)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    auth.chmod(0o640);os.chown(auth,0,grp.getgrnam('wc-panel').gr_gid)
    started=None;current=None;boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    # On a panel with a backlight this ticks every second. The two
    # openssl parses were about 160 ms of CPU per tick, so the certificate is
    # re-read only when the file changes, and addresses every BASIC_SECONDS.
    certificate=Certificate();basic_at=None;units=Every(units_active,BASIC_SECONDS)
    while True:
        pem,hostname,digest=certificate.read()
        if current!=digest:
            publish('cert.pem',pem)
            publish('browser.json',json.dumps(dict(hostname=hostname,certificate_sha256=digest,profile=value['profile'],size=[width,height])))
            current=digest
        if basic_at is None or time.monotonic()-basic_at>=BASIC_SECONDS:
            publish('basic.json',json.dumps(basic()));basic_at=time.monotonic()
        from wc_identity import setup_code
        code=setup_code()
        if code:publish('setup-code',code)
        else:(RUN/'setup-code').unlink(missing_ok=True);PUBLISHED.pop('setup-code',None)
        # Every BASIC_SECONDS, not every tick: the kiosk is restarted no sooner
        # than 30 s after a start anyway, and readiness may lag by up to 10 s.
        active=units.get()
        if not active and (started is None or time.monotonic()-started>30):
            # reset-failed does not load an installed-but-never-started unit.
            subprocess.run(['/usr/bin/systemctl','reset-failed','wc-kiosk.service','wc-panel-xorg.service'],check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            subprocess.run(['/usr/bin/systemctl','start','--no-block','wc-kiosk.service'],check=True)
            started=time.monotonic()
        ready=Path('/run/wc-kiosk/ready')
        state['ready']=ready.exists() and ready.read_text().strip()==boot_id and active
        publish('state.json',json.dumps(state))
        if value['profile']==SLATE:
            activity=Path('/run/wc-kiosk/activity.json')
            try:blank=wc_slate7pro.idle_blank(json.loads(activity.read_text()),time.time(),activity.stat().st_mtime)
            except (OSError,ValueError):blank=False
            current_settings=display.settings() or value
            wc_slate7pro.backlight(current_settings.get('brightness',95),blank)
        time.sleep(1 if value['profile']==SLATE else 10)

if __name__=='__main__':main()

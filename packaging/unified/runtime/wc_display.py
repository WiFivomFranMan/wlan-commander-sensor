"""Explicit, persistent Pi 5 SPI-panel selection; no autodetection of unknown HATs."""
from pathlib import Path
from contextlib import contextmanager
import fcntl, hashlib, json, math, os, re, subprocess
from wc_identity import atomic
from wc_display_profiles import PI, SLATE, profile as panel_profile, current as current_panel
import wc_slate7pro

SETTINGS = Path('/data/settings/display.json')
CALIBRATION = Path('/data/settings/display-calibration.json')
RECALIBRATE = Path('/data/settings/display-recalibrate')
RUNTIME = Path('/run/wc-display')
# Written when a boot restored the owner's panel into the boot tree; the
# overlay is firmware-loaded, so it shows after the next restart (wc-update).
RESTORED = Path('/run/wlan-commander/display-restored')
PROFILE = 'cuqi-mhs35'
SIZE = [480,320]

def serial():
    if current_panel()['profile']==SLATE:return wc_slate7pro.identity()
    value=Path('/proc/device-tree/serial-number').read_text().rstrip('\0\n')
    if not re.fullmatch('[0-9a-fA-F]{8,32}',value): raise ValueError('Invalid device identity')
    return value.lower()

def supported():
    if current_panel()['profile']==SLATE:return wc_slate7pro.installed()
    return Path('/run/wc-board/board').is_file() and Path('/run/wc-board/board').read_text().strip()=='raspberry-pi-5'

def variant():
    if current_panel()['profile']==SLATE:return 'mt7987a'
    # Resolve the pinctrl identity rather than depending on gpiochip numbering.
    values=[p.read_bytes() for p in Path('/proc/device-tree').rglob('compatible')]
    if any(b'brcm,bcm2712d0-pinctrl\0' in v for v in values):return 'bcm2712d0'
    if any(b'brcm,bcm2712-pinctrl\0' in v for v in values):return 'bcm2712'
    raise ValueError('Unknown Pi 5 silicon variant')

def validate(value):
    if isinstance(value,dict) and value.get('profile')==SLATE:return wc_slate7pro.validate(value)
    if not isinstance(value,dict) or value.get('profile')!=PROFILE or type(value.get('enabled')) is not bool or type(value.get('orientation')) is not int or value['orientation'] not in (0,180):
        raise ValueError('Invalid touchscreen profile or orientation')
    if not isinstance(value.get('serial'),str) or not re.fullmatch('[0-9a-f]{8,32}',value['serial']) or value.get('variant') not in ('bcm2712','bcm2712d0'):
        raise ValueError('Invalid touchscreen device identity')
    refresh=value.get('refresh_hz',30)
    if type(refresh) is not int or refresh not in (30,60):raise ValueError('Invalid display refresh schedule')
    return value

def settings():
    if not SETTINGS.exists():return None
    return validate(json.loads(SETTINGS.read_text()))

def validate_calibration(value, identity, profile=PI):
    panel=panel_profile(profile)
    if not isinstance(value,dict) or value.get('serial')!=identity or value.get('size')!=list(panel['size']) or value.get('driver')!=panel['framebuffer'] or value.get('normalized_raw_max')!=4095 or value.get('center_in_fit') is not False:
        raise ValueError('Calibration does not match this panel/device')
    coefficients=value.get('coefficients')
    if not isinstance(coefficients,list) or len(coefficients)!=2 or any(not isinstance(row,list) or len(row)!=3 for row in coefficients):raise ValueError('Invalid calibration matrix')
    if not all(type(v) in (int,float) and math.isfinite(v) for row in coefficients for v in row):raise ValueError('Invalid calibration coefficient')
    corners=value.get('corner_errors_pixels')
    if not isinstance(corners,list):raise ValueError('Invalid calibration validation')
    errors=corners+[value.get('center_validation_error_pixels',float('inf'))]
    if len(errors)!=5 or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=12 for v in errors):raise ValueError('Calibration validation failed')
    a,b,_=coefficients[0];d,e,_=coefficients[1]
    if abs(a*e-b*d)<=10000:raise ValueError('Degenerate calibration')
    return value

def calibration(identity=None):
    if RECALIBRATE.exists() or not CALIBRATION.exists():return None
    return validate_calibration(json.loads(CALIBRATION.read_text()),identity or serial(),current_panel()['profile'])

def matrix(value, orientation):
    panel=panel_profile(SLATE if value.get('driver')=='st7789p3' else PI)
    width,height=panel['size'];xmax=width-1;ymax=height-1
    validate_calibration(value,value['serial'],panel['profile'])
    a,b,c=value['coefficients'][0];d,e,f=value['coefficients'][1]
    if orientation==180:a,b,c,d,e,f=-a,-b,xmax-c,-d,-e,ymax-f
    elif orientation!=0:raise ValueError('Invalid orientation')
    return [a/xmax,b/xmax,c/xmax,d/ymax,e/ymax,f/ymax,0,0,1]

def boot_config(boot, value):
    """wc-display.cfg for this boot tree and setting, or None when the tree has no panel assets."""
    if value and value.get('profile')==SLATE:raise ValueError('Slate display has no Pi boot assets')
    manifest=boot/'wc-display-profiles.json'
    if not manifest.exists():return None  # Older compatible roots recover headlessly.
    if value is not None:validate(value)
    name=None
    if value and value['enabled']:
        suffix='-60hz' if value.get('refresh_hz',30)==60 else ''
        name=f"wc-{PROFILE}-{value['variant']}-{value['orientation']}{suffix}.dtb"
        hashes=json.loads(manifest.read_text())['assets']
        if name not in hashes or hashlib.sha256((boot/name).read_bytes()).hexdigest()!=hashes[name]:raise ValueError('Panel boot asset changed')
    config='# Explicit owner-selected touchscreen profile.\n'
    if name:config+='[pi5]\n[0x'+value['serial'][-8:]+']\ndevice_tree='+name+'\n[all]\n'
    return config

def personalize(boot, value=None):
    """Apply only profile assets present in this verified boot tree."""
    boot=Path(boot);value=settings() if value is None else value
    config=boot_config(boot,value)
    if config is None:return False
    atomic(boot/'wc-display.cfg',config,0o644)
    return True

def restore_boot(boot=Path('/boot/firmware')):
    """Every boot, before the panel and kiosk start: the boot tree carries the owner's panel.

    An image staged by an updater without the display step would boot without
    it; this keeps the setting whoever staged the image. Writes only when the
    boot tree differs, then re-hashes the tree in its manifest as configure() does.
    """
    if current_panel()['profile']==SLATE or not supported():return 'not-applicable'
    value=settings()
    if not value:return 'none'
    boot=Path(boot);config=boot_config(boot,value)
    if config is None:return 'no-assets'
    current=boot/'wc-display.cfg'
    if current.exists() and current.read_text()==config:return 'unchanged'
    import contract
    atomic(current,config,0o644)
    manifest=boot/'wc-manifest.json';metadata=json.loads(manifest.read_text())
    metadata['boot_tree_sha256']=contract.tree_hash(boot)
    atomic(manifest,json.dumps(metadata,indent=2)+'\n',0o644)
    RESTORED.parent.mkdir(parents=True,exist_ok=True);RESTORED.write_text(json.dumps(value)+'\n')
    return 'applied'

def status():
    value=settings();panel=current_panel();profile=panel['profile']
    available=supported()
    valid=False
    try:valid=calibration() is not None if available else False
    except (OSError,ValueError):pass
    running={}
    if (RUNTIME/'state.json').exists():
        try:running=json.loads((RUNTIME/'state.json').read_text())
        except (OSError,ValueError):pass
    enabled=bool(value and value['enabled'])
    orientation=value['orientation'] if value else 0
    refresh=value.get('refresh_hz',panel['refresh'][0]) if value else panel['refresh'][0]
    return dict(supported=available,profile=profile,size=list(panel['size']),refresh_options=list(panel['refresh']),brightness=value.get('brightness',95) if value and profile==SLATE else None,enabled=enabled,orientation=orientation,refresh_hz=refresh,calibrated=valid,
        active=bool(running.get('ready')),reboot_required=(enabled!=bool(running.get('enabled')) or (enabled and (running.get('orientation')!=orientation or running.get('refresh_hz',30)!=refresh)) or RECALIBRATE.exists()))

AB_LOCK='/run/lock/wc-ab.lock'  # wc_ab's lock: no staging or commit during a boot-tree change

@contextmanager
def maintenance():
    import wc_resources
    with open(AB_LOCK,'a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        lease=wc_resources.call(dict(op='acquire',resources=['maintenance'],owner='Touchscreen configuration'))
        with wc_resources.attached(lease['token']):yield

def configure(enabled,profile,orientation,refresh_hz=None,brightness=None):
    if current_panel()['profile']==SLATE:return wc_slate7pro.configure(enabled,profile,orientation,refresh_hz,brightness)
    if brightness is not None:raise ValueError('This panel has no PWM brightness control')
    if not supported():raise ValueError('Touchscreen profile requires a Pi 5')
    previous=settings() or {}
    refresh=previous.get('refresh_hz',30) if refresh_hz is None else refresh_hz
    value=validate(dict(enabled=enabled,profile=profile,orientation=orientation,refresh_hz=refresh,serial=serial(),variant=variant()))
    import wc_ab,contract
    with maintenance():
        state=wc_ab.boot_state()
        if not state['ab'] or state['mixed'] or state['is_tryboot'] or state['active_set']!=state['default_set']:raise ValueError('Finish the image trial before changing boot settings')
        boot=Path('/boot/firmware');cfg=boot/'wc-display.cfg';mf=boot/'wc-manifest.json'
        old=cfg.read_text();old_manifest=mf.read_text()
        try:
            if not personalize(boot,value):raise ValueError('This image does not include panel boot assets')
            metadata=json.loads(old_manifest);metadata['boot_tree_sha256']=contract.tree_hash(boot)
            atomic(mf,json.dumps(metadata,indent=2)+'\n',0o644)
            atomic(SETTINGS,json.dumps(value,indent=2)+'\n')
        except BaseException:
            atomic(cfg,old,0o644);atomic(mf,old_manifest,0o644);raise
    return status()

def recalibrate():
    value=settings()
    if not value or not value['enabled'] or value['serial']!=serial():raise ValueError('Enable this device touchscreen first')
    atomic(RECALIBRATE,'Requested by owner; calibrate at next startup.\n')
    return status()

if __name__ == '__main__':
    import sys
    if sys.argv[1:] != ['restore-boot']:raise SystemExit('usage: wc_display.py restore-boot')
    print(restore_boot())

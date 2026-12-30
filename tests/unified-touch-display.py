#!/usr/bin/env python3
"""Device binding, orientation, independent calibration validation and private pipe."""
import hashlib, importlib.util, json, os, queue, threading
from pathlib import Path
import sys, tempfile, unittest
from unittest.mock import patch
BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'packaging/unified/runtime'))
import wc_display as display
import wc_kiosk as kiosk
from wc_touch_calibration import calibrate, project
from wc_kiosk_transport import Pipe
from wc_kiosk import Host, allowed

class Maintenance(unittest.TestCase):
    """Touchscreen configuration holds maintenance and gives it back (real Registry rules)."""
    def test_the_reservation_is_given_back_after_configuring(self):
        import wc_resources
        pid=os.getpid()
        registry=wc_resources.Registry(identity=lambda p:'started' if p==pid else None,external=lambda _:[],profile=lambda:None)
        call=lambda request,path=None,timeout=10:json.loads(json.dumps(registry.dispatch(request,pid)))
        with tempfile.TemporaryDirectory() as temp,patch.object(display,'AB_LOCK',temp+'/wc-ab.lock'),patch.object(wc_resources,'call',side_effect=call):
            with display.maintenance():
                self.assertEqual(registry.status()[0]['owner'],'Touchscreen configuration')
            self.assertEqual(registry.status(),[])

class Display(unittest.TestCase):
    def calibration(self):
        targets=[(40,40),(439,40),(439,279),(40,279),(240,160)]
        raw=[(717,3651.5),(697,608),(3446,528),(3493,3641),(2106,2084)]
        data=dict(serial='00112233445566aa',framebuffer=dict(name='fb_ili9486',width=480,height=320),axes={a:dict(minimum=0,maximum=4095) for a in ['x','y']},targets=targets,
                  contacts=[dict(end=[0,0],samples=[dict(x=x,y=y) for _ in range(4)]) for x,y in raw])
        return data,calibrate(data,[1,2,3,4,5])
    def test_known_physical_taps_and_case_rotation(self):
        data,cal=self.calibration();display.validate_calibration(cal,data['serial'])
        self.assertLess(cal['center_validation_error_pixels'],3)
        for orientation in [0,180]:
            matrix=display.matrix(cal,orientation)
            for point,target in zip(cal['raw_medians'],data['targets']):
                u,v=[x/4095 for x in point]
                x=(matrix[0]*u+matrix[1]*v+matrix[2])*479
                y=(matrix[3]*u+matrix[4]*v+matrix[5])*319
                expected=target if orientation==0 else [479-target[0],319-target[1]]
                self.assertLess(abs(x-expected[0]),3);self.assertLess(abs(y-expected[1]),3)
    def test_center_tap_cannot_be_fitted_away(self):
        data,_=self.calibration();data['contacts'][4]['samples']=[dict(x=3000,y=3000)]*4
        with self.assertRaisesRegex(AssertionError,'Center'):calibrate(data,[1,2,3,4,5])
    def test_calibration_from_other_device_or_bad_validation_rejected(self):
        _,cal=self.calibration()
        with self.assertRaises(ValueError):display.validate_calibration(cal,'ffffffffffffffff')
        for value in [None,[],{},dict(cal,corner_errors_pixels=None),dict(cal,center_in_fit=True),dict(cal,coefficients=[[float('nan'),1,1],[1,1,1]])]:
            with self.assertRaises(ValueError):display.validate_calibration(value,cal['serial'])
    def test_older_boot_has_no_profile_and_hash_mismatch_never_selects_dtb(self):
        with tempfile.TemporaryDirectory() as tmp:
            boot=Path(tmp);value=dict(enabled=True,profile=display.PROFILE,orientation=180,serial='00112233445566aa',variant='bcm2712d0')
            self.assertFalse(display.personalize(boot,value));self.assertFalse((boot/'wc-display.cfg').exists())
            name='wc-cuqi-mhs35-bcm2712d0-180.dtb';(boot/name).write_bytes(b'changed')
            (boot/'wc-display-profiles.json').write_text(json.dumps(dict(assets={name:'0'*64})))
            with self.assertRaisesRegex(ValueError,'changed'):display.personalize(boot,value)
            self.assertFalse((boot/'wc-display.cfg').exists())
            digest=hashlib.sha256((boot/name).read_bytes()).hexdigest()
            (boot/'wc-display-profiles.json').write_text(json.dumps(dict(assets={name:digest})))
            self.assertTrue(display.personalize(boot,value))
            self.assertEqual((boot/'wc-display.cfg').read_text(),
                             '# Explicit owner-selected touchscreen profile.\n[pi5]\n[0x445566aa]\ndevice_tree='+name+'\n[all]\n')
    def staged_by_an_updater_without_the_display_step(self, tmp):
        # A boot tree as an old stage() leaves it: verified panel assets, the
        # image's default wc-display.cfg, and the signed manifest's tree hash.
        sys.path.insert(0,str(BASE/'packaging/unified'))
        import contract
        boot=Path(tmp)/'boot';boot.mkdir()
        name='wc-cuqi-mhs35-bcm2712d0-180.dtb';(boot/name).write_bytes(b'verified panel asset')
        (boot/'wc-display-profiles.json').write_text(json.dumps(dict(assets={name:hashlib.sha256(b'verified panel asset').hexdigest()})))
        (boot/'wc-display.cfg').write_text('# Explicit owner-selected touchscreen profile.\n')
        (boot/'wc-manifest.json').write_text(json.dumps(dict(version='2.1.36',boot_tree_sha256=contract.tree_hash(boot)))+'\n')
        settings=Path(tmp)/'display.json'
        settings.write_text(json.dumps(dict(enabled=True,profile=display.PROFILE,orientation=180,serial='00112233445566aa',variant='bcm2712d0')))
        return boot,name,settings,contract
    def test_the_trial_boot_restores_the_owners_panel_whoever_staged_it(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(display,'supported',return_value=True):
            boot,name,settings,contract=self.staged_by_an_updater_without_the_display_step(tmp)
            restored=Path(tmp)/'run/display-restored'
            with patch.object(display,'SETTINGS',settings),patch.object(display,'RESTORED',restored):
                self.assertEqual(display.restore_boot(boot),'applied')
                self.assertIn('device_tree='+name,(boot/'wc-display.cfg').read_text())
                self.assertEqual(json.loads((boot/'wc-manifest.json').read_text())['boot_tree_sha256'],contract.tree_hash(boot))
                self.assertTrue(restored.exists())          # the overlay takes effect after one restart
                restored.unlink()
                self.assertEqual(display.restore_boot(boot),'unchanged')   # every later boot writes nothing
                self.assertFalse(restored.exists())
    def test_restore_is_inert_without_an_owner_setting_or_off_a_pi5(self):
        with tempfile.TemporaryDirectory() as tmp:
            boot,_,settings,_=self.staged_by_an_updater_without_the_display_step(tmp)
            before=(boot/'wc-display.cfg').read_text()
            with patch.object(display,'SETTINGS',Path(tmp)/'none.json'),patch.object(display,'supported',return_value=True):
                self.assertEqual(display.restore_boot(boot),'none')
            with patch.object(display,'SETTINGS',settings),patch.object(display,'supported',return_value=False):
                self.assertEqual(display.restore_boot(boot),'not-applicable')
            self.assertEqual((boot/'wc-display.cfg').read_text(),before)
    def test_expert_navigation_is_same_device_https_only(self):
        own='https://WC-sensor.local'
        self.assertTrue(allowed(own+'/tools/kismet/',own))
        for url in ['http://WC-sensor.local/','https://other.local/','https://user:pass@WC-sensor.local/','https://WC-sensor.local:8443/','file:///etc/passwd','javascript:alert(1)']:
            self.assertFalse(allowed(url,own))
    def test_refresh_selection_requires_verified_matching_assets(self):
        value=dict(enabled=True,profile=display.PROFILE,orientation=180,serial='00112233445566aa',variant='bcm2712d0',refresh_hz=60)
        for bad in (True,'60',0,59,120,None):
            with self.subTest(refresh=bad),self.assertRaisesRegex(ValueError,'refresh'):
                display.validate(dict(value,refresh_hz=bad))
        with tempfile.TemporaryDirectory() as tmp:
            boot=Path(tmp);name='wc-cuqi-mhs35-bcm2712d0-180-60hz.dtb'
            (boot/'wc-display-profiles.json').write_text(json.dumps(dict(assets={})))
            with self.assertRaises(ValueError):display.personalize(boot,value)
            self.assertFalse((boot/'wc-display.cfg').exists())
            (boot/name).write_bytes(b'verified sixty-hertz asset')
            digest=hashlib.sha256((boot/name).read_bytes()).hexdigest()
            (boot/'wc-display-profiles.json').write_text(json.dumps(dict(assets={name:digest})))
            self.assertTrue(display.personalize(boot,value))
            self.assertIn('device_tree='+name,(boot/'wc-display.cfg').read_text())
            (boot/name).write_bytes(b'changed')
            with self.assertRaises(ValueError):display.personalize(boot,value)
    def test_external_return_does_not_block_navigation_dispatcher(self):
        host=Host.__new__(Host);host.origin='https://WC-sensor.local';host.session='page'
        calls=[];host.browser=type('Browser',(),{'call':lambda _,*args:calls.append(args)})()
        actions=[];host.action=actions.append;host.external_notice=lambda:None
        host.handle_event(dict(method='Fetch.requestPaused',params=dict(requestId='request',request=dict(url='https://outside.example/'))))
        self.assertEqual(calls[0][0],'Fetch.failRequest');self.assertEqual(len(calls),1)
        self.assertEqual(actions,['home'])
    def test_expert_page_still_locks_when_sensor_api_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp);(directory/'browser.json').write_text('{}')
            host=Host.__new__(Host);host.info={};host.origin='https://WC-sensor.local';host.panel={'profile':display.PROFILE}
            host.browser=type('Browser',(),{'process':type('Process',(),{'poll':lambda _:None})()})()
            host.idle=type('Idle',(),{'seconds':lambda _:0})()
            host.locked=False;host.minimum_idle=0;host.ready=True;host.last_probe=0;host.editing=False
            answers=iter([dict(ready=False,edit=False),dict(available=False,overdue=False)])
            host.evaluate=lambda _:next(answers)
            with patch.object(kiosk,'DISPLAY',directory):
                with self.assertRaisesRegex(RuntimeError,'Sensor console unavailable'):host.update()
    def test_initial_probe_must_succeed_before_marking_console_ready(self):
        for available,overdue in [(None,False),(True,False),(False,False),(None,True)]:
            with self.subTest(available=available,overdue=overdue), tempfile.TemporaryDirectory() as tmp:
                directory=Path(tmp);(directory/'browser.json').write_text('{}')
                host=Host.__new__(Host);host.info={};host.origin='https://WC-sensor.local';host.panel={'profile':display.PROFILE}
                host.browser=type('Browser',(),{'process':type('Process',(),{'poll':lambda _:None})()})()
                host.idle=type('Idle',(),{'seconds':lambda _:0})()
                host.locked=False;host.minimum_idle=0;host.ready=False;host.editing=False;host.page_started=kiosk.time.monotonic()
                answers=iter([dict(ready=True,edit=False),dict(available=available,overdue=overdue)])
                host.evaluate=lambda _:next(answers)
                with patch.object(kiosk,'DISPLAY',directory),patch.object(kiosk,'RUN',directory):
                    if available is False or overdue:
                        with self.assertRaisesRegex(RuntimeError,'Sensor console unavailable'):host.update()
                    else:
                        with patch.object(kiosk.Path,'read_text',side_effect=['{}','test-boot-id']):host.update()
                    self.assertEqual(host.ready,available is True)
                    self.assertEqual((directory/'ready').exists(),available is True)
    @unittest.skipUnless(Path('/usr/bin/python3').exists(),'Linux pipe interpreter')
    def test_paused_navigation_is_serviced_while_command_waits(self):
        # Reproduce Chromium's request interception ordering. Navigation cannot
        # finish until the independent event dispatcher continues the request.
        with tempfile.TemporaryDirectory() as tmp:
            fake=Path(tmp)/'browser.py'
            fake.write_text("""import os,json
def send(value):os.write(4,json.dumps(value).encode()+b'\\0')
b=b'';navigation=None
while True:
 b+=os.read(3,4096)
 while b'\\0' in b:
  raw,b=b.split(b'\\0',1);m=json.loads(raw)
  if m['method']=='Page.navigate':
   navigation=m['id'];send(dict(method='Fetch.requestPaused',sessionId='page',params=dict(requestId='request',request=dict(url=m['params']['url']))))
  elif m['method']=='Fetch.continueRequest':
   send(dict(id=m['id'],result={}));send(dict(id=navigation,result=dict(frameId='frame')))
""")
            host=Host.__new__(Host);host.events=queue.Queue(128);host.generation=1
            host.origin='https://WC-sensor.local';host.session='page'
            host.browser=Pipe(['/usr/bin/python3',str(fake)],lambda value:host.event(1,value))
            threading.Thread(target=host.run_events,daemon=True).start()
            try:
                # ARM64 interpreter startup under QEMU can exceed one second.
                result=host.browser.call('Page.navigate',dict(url=host.origin+'/'),host.session,timeout=10)
                self.assertEqual(result,dict(frameId='frame'))
            finally:
                host.generation+=1;browser=host.browser;host.browser=None;browser.close()
    @unittest.skipUnless(Path('/usr/bin/python3').exists(),'Linux pipe interpreter')
    def test_pipe_round_trip_and_timeout_do_not_expose_a_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake=Path(tmp)/'browser.py';fake.write_text("import os,json\nb=b''\nwhile True:\n b+=os.read(3,4096)\n while b'\\0' in b:\n  r,b=b.split(b'\\0',1);m=json.loads(r)\n  if m['method']!='ignore':os.write(4,json.dumps(dict(id=m['id'],result=dict(echo=m['params']))).encode()+b'\\0')\n")
            pipe=Pipe(['/usr/bin/python3',str(fake)])
            try:
                self.assertEqual(pipe.call('echo',dict(value=42)),dict(echo=dict(value=42)))
                with self.assertRaises(TimeoutError):pipe.call('ignore',timeout=.05)
                self.assertEqual(pipe.call('echo',dict(value=43)),dict(echo=dict(value=43)))
            finally:pipe.close()

if __name__=='__main__':unittest.main()

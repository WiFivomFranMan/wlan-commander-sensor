#!/usr/bin/env python3
"""Unprivileged local console, private browser pipe and native touch controls."""
from pathlib import Path
import hashlib, json, os, queue, shutil, subprocess, threading, time
from urllib.parse import urlsplit
from wc_kiosk_transport import Pipe
from wc_kiosk_idle import Idle
from wc_display_profiles import browser_geometry, profile as panel_profile, PI, SLATE
from wc_identity import atomic
from wc_slate7pro import BLANK_SECONDS

RUN=Path('/run/wc-kiosk');DISPLAY=Path('/run/wc-display')
API='/api/v2/commander'
IDLE_SECONDS=300

def console_ready(hostname,certificate,port=443):
    """Gate browser startup on verified loopback HTTPS, including API readiness."""
    import http.client, socket, ssl
    context=ssl.create_default_context(cafile=str(certificate))
    class Local(http.client.HTTPSConnection):
        def connect(self):
            self.sock=context.wrap_socket(socket.create_connection(('127.0.0.1',port),timeout=1.5),server_hostname=hostname)
    connection=Local(hostname,port,context=context,timeout=1.5)
    try:
        connection.request('GET',API+'/setup/state')
        response=connection.getresponse();data=response.read(4097)
        if response.status!=200 or len(data)>4096:
            raise RuntimeError('Local console is not ready')
        try:value=json.loads(data)
        except (ValueError,UnicodeDecodeError):raise RuntimeError('Local console is not ready') from None
        if not isinstance(value,dict) or type(value.get('setup_required')) is not bool:
            raise RuntimeError('Local console is not ready')
    finally:connection.close()

def health_probe_script(url):
    # Fetch asynchronously: the input worker must never await a network probe.
    # A document needs a successful first probe. Once ready, tolerate one
    # transport failure on a busy small board; invalid API replies and repeated
    # failures still close the console. Navigation resets the probe state.
    return """(()=>{const now=performance.now();let p=window.__wcPanelHealth;
      if(!p)p=window.__wcPanelHealth={pending:false,available:null,started:-Infinity,failures:0,reason:null,status:null};
      if(!p.pending&&now-p.started>=5000){p.pending=true;p.started=now;
        fetch(URL,{cache:'no-store',credentials:'omit',signal:AbortSignal.timeout(3000)})
          .then(async r=>{p.status=r.status;try{const s=await r.json();p.available=r.ok&&typeof s?.setup_required==='boolean';p.failures=0;
              p.reason=p.available?null:!r.ok?'http':'schema'}
            catch{p.available=false;p.reason='json'}})
          .catch(e=>{p.status=null;p.reason=e?.name==='TimeoutError'?'timeout':'network';p.failures++;if(p.available!==true||p.failures>=2)p.available=false})
          .finally(()=>{p.pending=false});}
      return {available:p.available,pending:p.pending,failures:p.failures,
        age_ms:now-p.started,overdue:p.pending&&now-p.started>5000,reason:p.reason,status:p.status};})()""".replace('URL',json.dumps(url))

def allowed(url,origin):
    value=urlsplit(url);own=urlsplit(origin)
    return value.scheme==own.scheme=='https' and value.hostname==own.hostname and value.port in (None,443) and not value.username and not value.password

def trust():
    info=json.loads((DISPLAY/'browser.json').read_text());pem=(DISPLAY/'cert.pem').read_bytes()
    if hashlib.sha256(pem).hexdigest()!=info['certificate_sha256']:raise ValueError('Certificate publication in progress')
    database=Path.home()/'.pki/nssdb';database.mkdir(parents=True,exist_ok=True)
    if not (database/'cert9.db').exists():subprocess.run(['certutil','-d','sql:'+str(database),'-N','--empty-password'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    subprocess.run(['certutil','-d','sql:'+str(database),'-D','-n','WLAN Commander local device'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    subprocess.run(['certutil','-d','sql:'+str(database),'-A','-n','WLAN Commander local device','-t','P,,','-i',str(DISPLAY/'cert.pem')],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    return info

def keyboard_settings(panel=None):
    panel=panel or panel_profile(PI);width,height=panel['size'];keys=panel['keyboard_height']
    from gi.repository import Gio
    settings={
        'org.onboard':dict(layout='Compact',**{'start-minimized':True,'show-status-icon':False,'show-tooltips':False}),
        'org.onboard.window':{'docking-enabled':True,'docking-shrink-workarea':False,'docking-edge':'bottom','force-to-top':True,'window-decoration':False,'window-handles':''},
        'org.onboard.window.landscape':{'dock-height':keys,'dock-width':width,'dock-expand':True,'width':width,'height':keys,'x':0,'y':height-keys},
        'org.onboard.auto-show':{'enabled':False},
        'org.onboard.lockdown':{'disable-preferences':True,'disable-quit':True,'disable-touch-handles':True},
        'org.onboard.typing-assistance.word-suggestions':{'enabled':False,'auto-learn':False,'stealth-mode':True}}
    for schema,values in settings.items():
        instance=Gio.Settings.new(schema)
        for key,value in values.items():
            if type(value) is bool:instance.set_boolean(key,value)
            elif type(value) is int:instance.set_int(key,value)
            else:instance.set_string(key,value)
    Gio.Settings.sync()

class Host:
    def __init__(self):
        import gi
        gi.require_version('Gtk','3.0')
        from gi.repository import Gtk, Gdk, GLib, Gio
        self.Gtk,self.Gdk,self.GLib,self.Gio=Gtk,Gdk,GLib,Gio
        self.browser=None;self.session=None;self.target=None;self.window_id=None;self.info=None
        self.locked=True;self.editing=False;self.keyboard=False;self.work=queue.Queue(128);self.events=queue.Queue(128);self.generation=0;self.pending_tick=False
        self.idle=Idle();self.minimum_idle=0;self.ready=False;self.last_status=0;self.last_probe=0
        self.panel=browser_geometry(json.loads((DISPLAY/'browser.json').read_text()))
        width,height=self.panel['size']
        css=Gtk.CssProvider();css.load_from_data(b'window{background:#102334;color:#e5f7fb}button{font-size:16px;background:#173b51;color:#e5f7fb;border:1px solid #397a91;border-radius:3px;padding:2px}label{font-size:18px}.wc-slate-toolbar button{min-width:0;padding:0;font-size:13px}.wc-slate-toolbar button label{font-size:13px}')
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(),css,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.bar=self.window(0,0,width,44,Gdk.WindowTypeHint.DOCK)
        row=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,spacing=0)
        if self.panel['profile']==SLATE:
            row.set_homogeneous(True);row.get_style_context().add_class('wc-slate-toolbar')
        for label,action in [('Home','home'),('Back','back'),('Up','up'),('Down','down'),('Keys','keys'),('Lock','lock')]:
            button=Gtk.Button(label=label);button.set_size_request(width//6,44);button.set_can_focus(False)
            button.connect('clicked',lambda _,a=action:self.action(a));row.pack_start(button,True,True,0)
        self.bar.add(row);self.bar.show_all()
        self.cover=self.window(0,44,width,height-44,Gdk.WindowTypeHint.DOCK)
        box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=12);box.set_border_width(16)
        self.label=Gtk.Label(label='WLAN Commander\nStarting local console…');self.label.set_line_wrap(True);box.pack_start(self.label,True,True,0)
        self.unlock=Gtk.Button(label='Open console');self.unlock.set_size_request(-1,48);self.unlock.set_can_focus(False)
        self.unlock.connect('clicked',lambda _:self.action('unlock'));box.pack_start(self.unlock,False,False,0)
        self.cover.add(box);self.cover.show_all()
        self.keyboard_process=None
        if self.panel['profile']!=SLATE:
            keyboard_settings(self.panel)
            self.keyboard_process=subprocess.Popen(['/usr/bin/onboard'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.event_worker=threading.Thread(target=self.run_events,daemon=True);self.event_worker.start()
        self.worker=threading.Thread(target=self.run,daemon=True);self.worker.start()
        GLib.timeout_add(500,self.tick)
    def window(self,x,y,w,h,hint):
        win=self.Gtk.Window();win.set_decorated(False);win.set_resizable(False);win.set_accept_focus(False)
        win.set_type_hint(hint);win.set_keep_above(True);win.move(x,y);win.set_default_size(w,h)
        win.connect('delete-event',lambda *_:True);return win
    def action(self,action):
        if action=='lock':self.show_cover()
        try:self.work.put_nowait(('action',action))
        except queue.Full:self.show_cover()
    def show_cover(self):
        if threading.current_thread() is not threading.main_thread():
            self.GLib.idle_add(self.show_cover);return
        self.locked=True;self.cover.show_all();self.cover.present();self.bar.present()
    def show_browser(self):self.locked=False;self.cover.hide();self.bar.present()
    def message(self,text):self.GLib.idle_add(self.label.set_text,text)
    def external_notice(self):
        def show():
            dialog=self.Gtk.MessageDialog(transient_for=self.bar,modal=False,message_type=self.Gtk.MessageType.INFO,buttons=self.Gtk.ButtonsType.CLOSE,text='Open this on another device')
            dialog.format_secondary_text('Use the sensor’s web console on your phone or computer to open external links.')
            dialog.set_keep_above(True);dialog.connect('response',lambda d,_:d.destroy());dialog.show_all();dialog.move(20,60)
        self.GLib.idle_add(show)
    def tick(self):
        if not self.pending_tick:
            self.pending_tick=True
            try:self.work.put_nowait(('tick',None))
            except queue.Full:self.pending_tick=False
        return True
    def event(self,generation,value):
        if value.get('method') in ('Fetch.requestPaused','Target.targetCreated'):
            try:self.events.put_nowait((generation,value))
            except queue.Full:pass
    def run_events(self):
        # Navigation waits for its paused request to be continued. This must
        # run separately from the command worker and the pipe reader.
        while True:
            generation,event=self.events.get()
            if generation!=self.generation or not self.browser:continue
            try:self.handle_event(event)
            except Exception as error:
                if generation==self.generation:
                    print('Browser navigation control failed:',type(error).__name__,flush=True)
                    self.action('lock')
    def browser_call(self,method,params=None,session=None):
        # A cold browser on a slow board needs longer than the usual
        # three-second command allowance; retain a bounded private-pipe wait.
        return self.browser.call(method,params,session,timeout=15 if self.panel['profile']==SLATE else 3)
    def command(self,method,params=None):return self.browser_call(method,params,self.session)
    def evaluate(self,expression):
        result=self.command('Runtime.evaluate',dict(expression=expression,awaitPromise=True,returnByValue=True))
        if result.get('exceptionDetails'):raise RuntimeError('Page operation failed')
        return result.get('result',{}).get('value')
    def start_browser(self):
        self.stop_browser();self.info=trust();self.origin='https://'+self.info['hostname'];self.home=self.origin+'/?panel=1#/touch'
        # A running nginx/uvicorn process does not imply the API has finished
        # importing. Keep the cover locked and use the existing retry backoff
        # before creating Chromium, rather than loading an upstream error page.
        console_ready(self.info['hostname'],DISPLAY/'cert.pem')
        profile=RUN/'profile';shutil.rmtree(profile,ignore_errors=False) if profile.exists() else None
        profile.mkdir(mode=0o700)
        default=profile/'Default';default.mkdir(mode=0o700)
        preferences={'credentials_enable_service':False,'profile':{'password_manager_enabled':False,'default_content_setting_values':{'notifications':2}},
                     'download':{'default_directory':'/data/console-downloads','prompt_for_download':False,'directory_upgrade':True}}
        (default/'Preferences').write_text(json.dumps(preferences))
        initial=self.home
        if (DISPLAY/'setup-code').exists():
            code=(DISPLAY/'setup-code').read_text().strip()
            if len(code)==26 and all(c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567' for c in code):initial=self.origin+'/?panel=1#setup='+code
        # The one-time claim code is sent through the private pipe, never argv.
        width,height=self.panel['size']
        args=['/usr/lib/chromium/chromium','--remote-debugging-pipe','--user-data-dir='+str(profile),'--app='+self.home,
              # Suppress Chromium's command-line infobar in this embedded host.
              # TLS verification and the renderer sandbox remain enabled.
              '--test-type=wc-panel','--no-first-run','--no-default-browser-check','--disable-gpu','--disable-dev-shm-usage','--disable-features=Translate',
              # --disable-background-networking alone left the component updater
              # running: with an uplink the kiosk fetched ~88 MB (a
              # TTS engine, a suggestion model, safety lists) into its RAM profile.
              '--disable-background-networking','--disable-component-update','--disable-sync','--disable-breakpad','--disable-session-crashed-bubble',
              '--force-renderer-accessibility','--password-store=basic','--window-position=0,44',f'--window-size={width},{height-44}',
              '--host-resolver-rules=MAP '+self.info['hostname']+' 127.0.0.1, EXCLUDE localhost']
        generation=self.generation
        with (RUN/'browser-errors.log').open('wb') as diagnostics:self.browser=Pipe(args,lambda event:self.event(generation,event),diagnostics)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            targets=self.browser.call('Target.getTargets',timeout=15)['targetInfos'];pages=[t for t in targets if t['type']=='page']
            if pages:break
            time.sleep(.2)
        else:raise RuntimeError('Browser page unavailable')
        self.target=pages[0]['targetId'];self.session=self.browser_call('Target.attachToTarget',dict(targetId=self.target,flatten=True))['sessionId']
        self.browser_call('Target.setDiscoverTargets',dict(discover=True))
        self.command('Page.enable');self.command('Network.enable')
        self.command('Fetch.enable',dict(patterns=[dict(urlPattern='*',resourceType='Document',requestStage='Request')]))
        script=(Path('/usr/share/wc-kiosk/panel.js')).read_text()
        if self.panel['profile']==SLATE:script+='\n'+Path('/usr/share/wc-kiosk/slate-keyboard.js').read_text()
        self.command('Page.addScriptToEvaluateOnNewDocument',dict(source=script))
        self.window_id=self.browser_call('Browser.getWindowForTarget',dict(targetId=self.target))['windowId']
        self.initial_url=initial;self.resize();self.command('Page.navigate',dict(url=initial))
        # App startup may finish this same URL before the pipe attaches, so
        # installing a future-document script alone does not cover this page.
        self.evaluate(script)
        self.ready=False;self.last_probe=0;self.page_started=time.monotonic()
    def stop_browser(self):
        self.generation+=1
        (RUN/'ready').unlink(missing_ok=True)
        if self.browser:self.browser.close()
        self.browser=None;self.session=None;self.ready=False
    def resize(self):
        if self.window_id and self.browser:
            panel=getattr(self,'panel',panel_profile(PI));width,total=panel['size']
            top=0 if self.keyboard and panel['profile']==SLATE else 44
            height=total-top-(panel['keyboard_height'] if self.keyboard else 0)
            if panel['profile']==SLATE:self.GLib.idle_add(self.bar.hide if self.keyboard else self.bar.show_all)
            self.browser_call('Browser.setWindowBounds',dict(windowId=self.window_id,bounds=dict(left=0,top=top,width=width,height=height,windowState='normal')))
            # Chromium's minimum native window size must not hide the editor
            # behind the docked keyboard on the small physical panel.
            self.command('Emulation.setDeviceMetricsOverride',dict(width=width,height=height,deviceScaleFactor=1,mobile=False,screenWidth=width,screenHeight=total))
    def write_state(self,name,text,key=None,heartbeat=None):
        # These /run files were rewritten twice a second (temp file, fsync,
        # rename): about 70% of the kiosk worker's CPU on a slow board. Write when
        # the key changes, or when a reader's freshness heartbeat is due.
        written=self.__dict__.setdefault('written',{})
        key=text if key is None else key;last=written.get(name)
        if last and last[0]==key and (heartbeat is None or time.monotonic()-last[1]<heartbeat):return
        atomic(RUN/name,text);written[name]=(key,time.monotonic())
    def keyboard_visible(self,visible):
        if self.panel['profile']==SLATE:
            self.keyboard=visible;self.resize();return
        try:
            connection=self.Gio.bus_get_sync(self.Gio.BusType.SESSION,None)
            connection.call_sync('org.onboard.Onboard','/org/onboard/Onboard/Keyboard','org.onboard.Onboard.Keyboard','Show' if visible else 'Hide',None,None,self.Gio.DBusCallFlags.NONE,1000,None)
            self.keyboard=visible;self.resize()
        except Exception:self.message('Keyboard is starting. Try Keys again.')
    def logout(self):
        self.GLib.idle_add(self.show_cover);self.keyboard_visible(False)
        if self.browser:
            try:
                self.evaluate("(async()=>{const r=await fetch('"+self.origin+API+"/auth/session',{credentials:'same-origin'});if(r.ok){const s=await r.json();await fetch('"+self.origin+API+"/auth/session',{method:'DELETE',credentials:'same-origin',headers:{'X-WC-CSRF':s.csrf}})}})()")
            except (RuntimeError,TimeoutError,OSError):pass
        # All expert tool sessions, browser storage, typed values and owner cookies
        # are discarded. Passive job lifetime remains controlled by its worker.
        self.start_browser()
    def handle_event(self,event):
        params=event.get('params',{})
        if event['method']=='Target.targetCreated':
            target=params['targetInfo']
            if target['type']=='page' and target['targetId']!=self.target:
                self.browser.call('Target.closeTarget',dict(targetId=target['targetId']))
        elif event['method']=='Fetch.requestPaused':
            request=params['requestId'];url=params['request']['url'];session=event.get('sessionId',self.session)
            if allowed(url,self.origin):self.browser.call('Fetch.continueRequest',dict(requestId=request),session)
            else:
                self.browser.call('Fetch.failRequest',dict(requestId=request,errorReason='BlockedByClient'),session)
                # Redirect through the command worker so this dispatcher stays
                # available to continue the home page's intercepted request.
                self.action('home');self.external_notice()
    def perform(self,action):
        if action=='lock':self.logout();return
        if action=='unlock':
            if not self.ready:return
            self.minimum_idle=self.idle.seconds();self.GLib.idle_add(self.show_browser);return
        if self.locked:return
        if action=='home':self.keyboard_visible(False);self.command('Page.navigate',dict(url=self.home))
        elif action=='back':
            history=self.command('Page.getNavigationHistory');index=history['currentIndex']
            if index>0:self.command('Page.navigateToHistoryEntry',dict(entryId=history['entries'][index-1]['id']))
            else:self.command('Page.navigate',dict(url=self.home))
        elif action in ('up','down'):
            amount=-150 if action=='up' else 150
            self.evaluate(f'window.__wcPanelScroll?.({amount})')
        elif action=='keys':self.keyboard_visible(not self.keyboard)
    def update(self):
        if not self.browser or self.browser.process.poll() is not None:
            self.GLib.idle_add(self.show_cover);self.keyboard=False;self.start_browser()
        info=json.loads((DISPLAY/'browser.json').read_text())
        if info!=self.info:self.logout()
        inactivity=self.idle.seconds()
        if getattr(self,'panel',{}).get('profile')==SLATE:
            # wc_display_setup blanks at BLANK_SECONDS and trusts this file for
            # five seconds: refresh it every two, and at once when input wakes
            # or idles the panel.
            self.write_state('activity.json',json.dumps(dict(idle_seconds=inactivity)),key=inactivity>=BLANK_SECONDS,heartbeat=2)
        # Ignore the server's polling session clock; only physical X input counts.
        if not self.locked and inactivity>=max(IDLE_SECONDS,self.minimum_idle+IDLE_SECONDS):self.logout()
        elif inactivity<self.minimum_idle:self.minimum_idle=0
        page=self.evaluate("(()=>{let active=document.activeElement;while(active?.tagName==='IFRAME'){try{const next=active.contentDocument?.activeElement;if(!next)break;active=next}catch{break}}return {state:document.readyState,protocol:location.protocol,helpers:window.__wcPanelHelpersInstalled===true,root:!!document.getElementById('root'),ready:location.protocol==='https:'&&document.readyState==='complete'&&!!document.getElementById('root')&&window.__wcPanelHelpersInstalled===true,edit:!!active?.matches('input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=file]):not([type=button]):not([type=submit]),textarea,[contenteditable=true]')}})()")
        if self.panel['profile']==SLATE:self.write_state('page-state.json',json.dumps({**(page or {}),'host_ready':self.ready,'locked':self.locked}))
        health=None
        if page and (page['ready'] or self.ready):
            health=self.evaluate(health_probe_script(self.origin+API+'/setup/state'))
            # age_ms changes every tick; it is kept in last-health-failure.json.
            if self.panel['profile']==SLATE:self.write_state('health-state.json',json.dumps(health and {k:v for k,v in health.items() if k!='age_ms'}))
            if not health or health['available'] is False or health['overdue']:
                if self.panel['profile']==SLATE:
                    # Keep fixed categories and numeric status across browser
                    # recovery, never response bodies, URLs or typed values.
                    atomic(RUN/'last-health-failure.json',json.dumps(dict(
                        health=health,monotonic=time.monotonic(),
                        boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())))
                raise RuntimeError('Sensor console unavailable')
        if page and page['ready'] and health and health['available'] is True and not self.ready:
            self.ready=True;(RUN/'ready').write_text(Path('/proc/sys/kernel/random/boot_id').read_text())
        elif not self.ready and time.monotonic()-self.page_started>=20:
            # Retry a TLS error page after first-boot clock synchronization.
            self.command('Page.navigate',dict(url=self.initial_url));self.page_started=time.monotonic()
        edit=bool(page and page['edit'])
        if not self.locked and edit!=self.editing:self.keyboard_visible(edit)
        self.editing=edit
        if self.locked and time.monotonic()-self.last_status>5:
            data=json.loads((DISPLAY/'basic.json').read_text());uptime=data['uptime_seconds']//60
            self.message('WLAN Commander\n'+data['hostname']+'\n'+(' · '.join(data['addresses']) or 'No LAN address')+f'\nUptime {uptime} min · Console locked')
            self.last_status=time.monotonic()
    def run(self):
        retry=0
        while True:
            kind,value=self.work.get()
            try:
                if kind=='event' and self.browser:self.handle_event(value)
                elif kind=='action' and self.browser:self.perform(value)
                elif kind=='tick' and time.monotonic()>=retry:self.update()
            except Exception as error:
                # Do not print browser expressions, URLs, typed values or tokens.
                print('Local console operation failed:',kind,type(error).__name__,flush=True)
                # Fixed categories distinguish a health failure from page/pipe
                # errors without publishing URLs, expressions or typed values.
                reasons={'Sensor console unavailable':'backend-health','Page operation failed':'page-script'}
                print('Recovery category:',reasons.get(str(error),'browser-transport'),flush=True)
                if self.browser:print('Browser status:',self.browser.process.poll(),'method:',getattr(self.browser,'last_method','starting'),flush=True)
                self.keyboard_visible(False)
                self.GLib.idle_add(self.show_cover);self.message('Local console is reconnecting…\nTools keep their existing job limits.')
                self.stop_browser();retry=time.monotonic()+5
            finally:
                if kind=='tick':self.pending_tick=False
    def main(self):
        try:self.Gtk.main()
        finally:
            self.stop_browser()
            if self.keyboard_process:self.keyboard_process.terminate()

if __name__=='__main__':
    if os.geteuid()==0:raise SystemExit('The local browser must be unprivileged')
    RUN.mkdir(mode=0o700,exist_ok=True)
    manager=subprocess.Popen(['/usr/bin/openbox','--config-file','/usr/share/wc-kiosk/openbox.xml'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:Host().main()
    finally:manager.terminate()

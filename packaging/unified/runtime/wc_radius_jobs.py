"""RADIUS jobs reuse the integration queue and physical resource broker."""
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time

import wc_radius
import wc_radius_config
import wc_radius_settings
import wc_radius_analysis as analysis
import wc_radius_reports
import wc_results
import wc_resources
import wc_time

NET = Path('/sys/class/net')
RECOVERY_SECONDS = 120  # a USB adapter can appear long after this service
_waiting = {}
KINDS = {'radius-live', 'radius-analyze', 'radius-probe'}
# A kind that earlier versions had. A saved job or an old client that names it gets this sentence.
GONE = {'radius-metering': 'Metering checks are not available on this sensor'}


def _interface(name):
    if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', name) or not (Path('/sys/class/net') / name).exists():
        raise ValueError('Select an existing capture interface')
    return name


def validate(principal, spec):
    from wc_radius_routes import RadiusJob
    if spec.get('kind') in GONE:
        raise ValueError(GONE[spec['kind']])
    try:
        RadiusJob.model_validate({'request_id':'validation',**spec})
    except ValueError as error:
        raise ValueError('Invalid RADIUS job settings') from error
    if spec['kind'] not in KINDS:
        raise ValueError('Unknown RADIUS job')
    integration = principal['kind'] == 'integration'
    if integration and 'radius:test' not in principal['scopes']:
        raise PermissionError('RADIUS test permission has not been granted')
    if integration and spec['seconds'] > principal['max_seconds']:
        raise PermissionError('Test exceeds the granted time limit')
    if spec.get('input_id'):
        import wc_radius_inputs
        private = wc_radius_inputs.read(spec['input_id'], principal)
    else:
        private = {}
    if spec['kind'] == 'radius-analyze':
        path, _ = wc_results.artifact(spec.get('artifact_id', ''))
        if path.suffix not in ('.pcap', '.pcapng') or path.stat().st_size > analysis.MAX_CAPTURE:
            raise ValueError('Select a PCAP/PCAPNG artifact up to 50 MiB')
        if integration and 'artifacts:read' not in principal['scopes']:
            # Uploaded captures are usable only by their uploader without artifact read.
            with wc_results.database() as db:
                row = db.execute('SELECT r.metadata FROM artifacts a JOIN runs r ON r.id=a.run_id WHERE a.id=?', (spec['artifact_id'],)).fetchone()
            if not row or json.loads(row[0]).get('caller') != principal['id']:
                raise PermissionError('Grant artifact access or upload your own capture')
        return None
    engine = spec.get('engine', 'freeradius')
    if engine not in wc_radius.ENGINES:
        raise ValueError('Unknown RADIUS engine')
    if spec['kind'] == 'radius-probe':
        if spec.get('target'):
            import wc_radius_probe
            wc_radius_probe.validate(spec, private, principal)
            return None
        username = wc_radius_config.name(spec.get('user', ''))
        user = wc_radius_config.model(engine)['users'].get(username)
        if not user or not user.get('password'):
            raise ValueError('Choose a managed password user for the local PAP probe')
        return None
    _interface(spec.get('interface'))
    if integration and spec['interface'] not in principal['interfaces']:
        raise PermissionError('Capture interface has not been granted')
    mode = spec.get('mode', 'passive')
    if mode not in ('passive', 'sta', 'ap'):
        raise ValueError('Choose passive, STA or AP mode')
    if mode != 'passive':
        wifi = _interface(spec.get('wifi_interface'))
        if integration and wifi not in principal['interfaces']:
            raise PermissionError('Wi-Fi interface has not been granted')
        import wc_capabilities
        radio = next((r for r in wc_capabilities.radio_inventory() if wifi in r['interfaces'] and r['verified']), None)
        if not radio or ('managed' if mode == 'sta' else 'AP') not in radio['modes']:
            raise ValueError('Radio does not support the requested role')
        import wc_capture
        _, states = wc_capture.preflight(wifi)
        if any(kind != 'managed' for _, kind, _ in states):
            raise ValueError('STA/AP testing requires an idle managed radio; remove existing monitors first')
        ssid = spec.get('ssid', '')
        if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or any(ord(c) < 32 for c in ssid):
            raise ValueError('Select a valid SSID')
        if engine != 'freeradius' or not wc_radius_settings.configured(engine)['eap_enabled']:
            raise ValueError('Enable FreeRADIUS EAP before a managed Wi-Fi test')
        if mode == 'sta':
            user = wc_radius_config.model(engine)['users'].get(spec.get('user'))
            if private.get('username'):
                if private.get('method','ttls')=='tls' or not private.get('password') or not private.get('ca_pem'):
                    raise ValueError('Temporary STA credentials require TTLS/PEAP, a password and trusted CA PEM')
                from cryptography import x509
                ca=x509.load_pem_x509_certificate(private['ca_pem'].encode())
                try:
                    if not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                        raise ValueError('Temporary STA trust needs a CA certificate')
                except x509.ExtensionNotFound as error:
                    raise ValueError('Temporary STA trust needs a CA certificate') from error
                if private.get('method')=='peap' and private.get('inner_method','mschapv2')!='mschapv2':
                    raise ValueError('PEAP requires MSCHAPv2')
            elif not user or user.get('method', 'pap') == 'pap':
                raise ValueError('Choose a managed EAP user or temporary trusted credentials')
            from wc_certificates import names_checked
            names_checked(spec.get('server_names') or [])
        else:
            frequency = spec.get('frequency')
            if not any(c['mhz'] == frequency and not any(c.get(k) for k in ('disabled', 'no_ir', 'radar')) for c in radio['frequencies']):
                raise ValueError('Choose an allowed non-DFS AP frequency')
    if spec.get('bridge_interface'):
        if mode != 'ap':
            raise ValueError('Bridging is available only for AP mode')
        _interface(spec['bridge_interface'])
        if integration and spec['bridge_interface'] not in principal['interfaces']:
            raise PermissionError('Bridge interface has not been granted')
        _bridge_check(spec['bridge_interface'])
    if spec.get('transfer_target'):
        if mode != 'sta':
            raise ValueError('Data transfer requires STA mode')
        if not shutil.which('dhcpcd'):
            raise ValueError('Install dhcpcd-base before running a managed Wi-Fi data transfer')
        try:
            _call(['ip', '-j', '-4', 'rule', 'show'])
        except subprocess.CalledProcessError as error:
            raise ValueError('This kernel lacks policy routing; install the updated Commander image before a Wi-Fi transfer') from error
        import wc_integrations
        wc_integrations.resolve_target(spec['transfer_target'], principal['networks'] if integration else ['0.0.0.0/0', '::/0'])
    return None


def _bridge_check(interface):
    # Never bridge a management/default-route/addressed interface.
    addresses = json.loads(subprocess.run(['ip', '-j', 'address', 'show', 'dev', interface], capture_output=True, text=True, check=True, timeout=5).stdout)
    if any(a.get('scope') != 'link' for entry in addresses for a in entry.get('addr_info', [])):
        raise ValueError('Bridge interface must have no assigned network addresses')
    routes = json.loads(subprocess.run(['ip', '-j', 'route', 'show', 'default'], capture_output=True, text=True, check=True, timeout=5).stdout)
    if any(r.get('dev') == interface for r in routes) or (Path('/sys/class/net') / interface / 'master').exists():
        raise ValueError('The management or already-bridged interface is protected')


def _stop(process):
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL); process.wait(timeout=5)


def _call(args, check=True):
    return subprocess.run(args, capture_output=True, text=True, check=check, timeout=10)


@contextmanager
def _radio(spec, scratch, cancelled, run_id, private=None):
    private = private or {}
    if spec.get('mode', 'passive') == 'passive':
        yield None
        return
    import wc_capture
    import wc_capabilities
    interface = spec['wifi_interface']
    _, states = wc_capture.preflight(interface)  # Recheck after reservation, before mutation.
    process = None; bridge = None; dhcp = None
    addresses = json.loads(_call(['ip','-j','address','show','dev',interface]).stdout)
    recovery = wc_radius.DATA / 'recovery' / (run_id + '.json')
    from wc_identity import atomic
    original = {'states':states,'interface':interface,'addresses':addresses,'bridge':None,'bridge_interface':spec.get('bridge_interface')}
    atomic(recovery, json.dumps(original))
    try:
        if spec['mode'] == 'sta':
            temporary = bool(private.get('username'))
            user = {'method':private.get('method','ttls'),'password':private.get('password')} if temporary else wc_radius_config.model(spec['engine'])['users'][spec['user']]
            method = user['method']; pki = str(wc_radius.DATA / 'pki/live')
            username = private['username'] if temporary else spec['user']
            ca_path = pki+'/ca.pem'
            if temporary:
                ca = scratch/'trusted-ca.pem'; ca.write_text(private['ca_pem']); ca.chmod(0o600); ca_path=str(ca)
            # Hex SSID and strictly quoted identities prevent supplicant configuration injection.
            from wc_radius_config import attribute_text
            names = ';'.join(spec['server_names'])
            config = ['ctrl_interface=' + str(scratch / 'control'), 'network={',
                      ' ssid=' + spec['ssid'].encode().hex(),
                      # PMF-required WPA2 Enterprise APs may advertise only the
                      # SHA256 AKM. Negotiate PMF while retaining legacy EAP APs.
                      ' key_mgmt=WPA-EAP WPA-EAP-SHA256', ' ieee80211w=1',
                      ' eap=' + {'peap': 'PEAP', 'ttls': 'TTLS', 'tls': 'TLS'}[method],
                      ' identity="' + attribute_text(username) + '"',
                      ' ca_cert="' + ca_path + '"', ' domain_match="' + names + '"']
            if method == 'tls':
                import wc_radius_pki
                identity = wc_radius_pki.user_id(spec['user'])
                config += [' client_cert="' + pki + '/' + identity + '.pem"', ' private_key="' + pki + '/' + identity + '-key.pem"']
            else:
                config += [' password="' + wc_radius_config.secret(user['password']) + '"',
                           ' phase2="'+{'pap':'auth=PAP','mschapv2':'auth=MSCHAPV2','gtc':'autheap=GTC'}[private.get('inner_method','mschapv2')]+'"']
            path = scratch / 'supplicant.conf'; path.write_text('\n'.join([*config, '}'])); path.chmod(0o600)
            process = subprocess.Popen(['wpa_supplicant', '-i', interface, '-c', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            if spec.get('transfer_target'):
                # Finite DHCP without replacing the sensor's management default route.
                deadline = time.monotonic()+min(45, spec['seconds'])
                while time.monotonic() < deadline and not cancelled():
                    if 'wpa_state=COMPLETED' in _call(['wpa_cli', '-p', str(scratch/'control'), '-i', interface, 'status'], check=False).stdout:
                        break
                    if process.poll() is not None:
                        raise ValueError('Supplicant exited before authentication')
                    time.sleep(.5)
                else:
                    raise ValueError('EAP authentication did not complete')
                dhcp_config = scratch/'dhcpcd.conf'
                import wc_radius_network
                lease_file=scratch/'dhcp-lease.json'
                hook=scratch/'dhcp-hook.py'
                wc_radius_network.dhcp_hook(hook,lease_file)
                original['dhcp_lease_file']=str(lease_file)
                atomic(recovery,json.dumps(original))
                dhcp_config.write_text('script '+str(hook)+'\nnogateway\nnoipv6\nnoipv4ll\n')
                dhcp = subprocess.Popen(['dhcpcd', '-4', '-G', '-B', '-t', '20', '-f', str(dhcp_config), interface], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            radio = next(r for r in wc_capabilities.radio_inventory() if interface in r['interfaces'])
            channel = next(c['channel'] for c in radio['frequencies'] if c['mhz'] == spec['frequency'])
            settings = wc_radius_settings.configured(spec['engine'])
            secret = (wc_radius.DATA / 'localhost-secret').read_text().strip()
            if spec.get('bridge_interface'):
                _bridge_check(spec['bridge_interface'])
                bridge = 'wcrad' + scratch.name[-6:]
                original['bridge'] = bridge
                atomic(recovery, json.dumps(original))
                _call(['ip', 'link', 'add', bridge, 'type', 'bridge'])
                _call(['ip', 'link', 'set', spec['bridge_interface'], 'master', bridge])
                _call(['ip', 'link', 'set', bridge, 'up'])
            lines = ['interface=' + interface, 'driver=nl80211', 'ssid2=' + spec['ssid'].encode().hex(),
                     'hw_mode=' + ('a' if spec['frequency'] >= 5000 else 'g'), 'channel=' + str(channel),
                     'ieee8021x=1', 'wpa=2', 'wpa_key_mgmt=WPA-EAP', 'rsn_pairwise=CCMP',
                     'auth_server_addr=127.0.0.1', 'auth_server_port=' + str(settings['auth_port']),
                     'auth_server_shared_secret=' + secret, 'acct_server_addr=127.0.0.1',
                     'acct_server_port=' + str(settings['acct_port']), 'acct_server_shared_secret=' + secret,
                     'own_ip_addr=127.0.0.1', 'ctrl_interface=' + str(scratch/'control')]
            if bridge:
                lines.append('bridge=' + bridge)
            path = scratch / 'hostapd.conf'; path.write_text('\n'.join(lines)+'\n'); path.chmod(0o600)
            process = subprocess.Popen(['/opt/wlanpi-profiler/bin/hostapd', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        yield process
    finally:
        try:
            _stop(dhcp)
        finally:
            try:
                _stop(process)
            finally:
                restore(recovery)


def restore(path):
    """Restore only recorded temporary state; keep a receipt if cleanup fails."""
    value=json.loads(path.read_text())
    failed=[]
    def attempt(args):
        try:_call(args)
        except (OSError,subprocess.SubprocessError):failed.append(args[0])
    if value.get('transfer_route'):
        import wc_radius_network
        # Keep the receipt and addresses if policy restoration is unconfirmed.
        wc_radius_network.restore(value['transfer_route'])
    if value.get('bridge') and (NET/value['bridge']).exists():  # gone after a restart, or since an earlier try
        attempt(['ip','link','set',value['bridge_interface'],'nomaster'])
        attempt(['ip','link','del',value['bridge']])
    interface=value['interface']
    original={(a['local'],a['prefixlen']) for r in value['addresses'] for a in r.get('addr_info',[])}
    try:
        current=json.loads(_call(['ip','-j','address','show','dev',interface]).stdout)
        present={(a['local'],a['prefixlen']) for row in current for a in row.get('addr_info',[])}
        for row in current:
            for addr in row.get('addr_info',[]):
                if (addr['local'],addr['prefixlen']) not in original and addr.get('scope')!='link':
                    attempt(['ip','addr','del',addr['local']+'/'+str(addr['prefixlen']),'dev',interface])
        for row in value['addresses']:
            for addr in row.get('addr_info',[]):
                if (addr['local'],addr['prefixlen']) not in present and addr.get('scope')!='link':
                    attempt(['ip','addr','replace',addr['local']+'/'+str(addr['prefixlen']),'dev',interface])
    except (OSError,subprocess.SubprocessError,ValueError):failed.append('address restoration')
    for name,kind,up in value['states']:
        attempt(['ip','link','set',name,'down'])
        attempt(['iw','dev',name,'set','type',kind])
        attempt(['ip','link','set',name,'up' if up else 'down'])
    if failed:
        raise ValueError('RADIUS radio restoration is unconfirmed; inspect the recovery receipt')
    path.unlink()


def recover():
    """Put back the radios of tests that were cut off. Called between jobs, and never holds them up.

    A receipt is tried again while its adapter is still on its way or in use. One that can't be used is kept as
    `.failed` to look at.
    """
    parent=wc_radius.DATA/'recovery'
    for path in sorted(parent.glob('*.json')) if parent.exists() else []:
        if not re.fullmatch(r'[0-9a-f]{32}\.json',path.name) or path.is_symlink():
            continue
        now=time.monotonic()
        wait=_waiting.setdefault(path.name,{'here':None})
        try:
            phy=NET/json.loads(path.read_text())['interface']/'phy80211'
            here=phy.exists()
            if here!=wait['here']:
                wait.update(here=here,since=now,due=now)
            if now<wait['due']:
                continue
            wait['due']=now+5
            if here:    # somebody may use the adapter by now
                lease=wc_resources.call({'op':'acquire','resources':[phy.resolve().name,'tool-radius'],'owner':'RADIUS test recovery','job':'radius'})
                with wc_resources.attached(lease['token']):
                    restore(path)
            else:       # the bridge and the route can go without it
                restore(path)
        except wc_resources.BusyError:
            wait['since']=now
            continue
        except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as error:
            if now-wait.get('since',-RECOVERY_SECONDS)<RECOVERY_SECONDS:
                continue
            print(f'RADIUS recovery of {path.name}: {error}',flush=True)
            path.replace(path.with_suffix('.failed'))
        _waiting.pop(path.name,None)


def _transfer(spec, principal, interface, cancelled, run_id):
    import wc_integrations
    import wc_radius_progress as progress
    import wc_radius_network
    target = wc_integrations.resolve_target(spec['transfer_target'], principal['networks'] if principal['kind']=='integration' else ['0.0.0.0/0','::/0'])
    if ':' in target:
        raise ValueError('Controlled transfer currently requires an IPv4 endpoint')
    maximum=spec.get('transfer_bytes',10*1024*1024)
    if type(maximum) is not int or not 1<=maximum<=10*1024*1024*1024:
        raise ValueError('Transfer size must be 1 byte through 10 GiB per direction')
    directions=['download','upload'] if spec.get('transfer_direction')=='both' else [spec.get('transfer_direction','download')]
    if any(d not in ('download','upload') for d in directions):
        raise ValueError('Invalid transfer direction')
    receipt=wc_radius.DATA/'recovery'/(run_id+'.json')
    lease_file=Path(json.loads(receipt.read_text())['dhcp_lease_file'])
    progress.write(run_id,'Waiting for station address')
    deadline=time.monotonic()+min(25,spec['seconds'])
    while time.monotonic()<deadline and not cancelled():
        addresses=json.loads(_call(['ip','-j','-4','address','show','dev',interface]).stdout)
        sources=[a['local'] for row in addresses for a in row.get('addr_info',[]) if a.get('scope')=='global']
        if sources and lease_file.is_file():break
        time.sleep(.25)
    else:raise ValueError('The station did not obtain an IPv4 address for transfer')
    counters=Path('/sys/class/net')/interface/'statistics'
    before=[int((counters/n).read_text()) for n in ('tx_bytes','rx_bytes')]
    acquired=next(a for row in addresses for a in row.get('addr_info',[]) if a.get('local')==sources[0])
    started=time.monotonic(); completed=0; measured={}; total=maximum*len(directions)
    deadline=started+min(spec.get('transfer_seconds',900),spec['seconds'])
    with wc_radius_network.transfer_route(interface,sources[0]+'/'+str(acquired['prefixlen']),target,receipt,lease_file):
        for direction in directions:
            count=0;last_progress=0
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as connection:
                connection.setsockopt(socket.SOL_SOCKET,socket.SO_BINDTODEVICE,interface.encode()+b'\0')
                connection.settimeout(5);connection.bind((sources[0],0));connection.connect((target,spec.get('transfer_port',19999)))
                connection.settimeout(.5);connection.sendall((direction.upper()+' '+str(maximum)+'\n').encode())
                block=b'\0'*65536
                while count<maximum and not cancelled() and time.monotonic()<deadline:
                    try:
                        if direction=='upload':count+=connection.send(block[:min(65536,maximum-count)])
                        else:
                            chunk=connection.recv(min(65536,maximum-count))
                            if not chunk:break
                            count+=len(chunk)
                    except socket.timeout:pass
                    now=time.monotonic()
                    if now-last_progress>=.25:
                        progress.write(run_id,'Transferring',bytes=completed+count,total_bytes=total,direction=direction,
                                       elapsed_seconds=round(now-started,1),percent=round(100*(completed+count)/total,1))
                        last_progress=now
                if cancelled():raise InterruptedError('Transfer cancelled')
                if count!=maximum:raise ValueError('Controlled transfer ended before its requested byte count')
                measured[direction]=count;completed+=count
    after=[int((counters/n).read_text()) for n in ('tx_bytes','rx_bytes')]
    progress.write(run_id,'Capture dwell',bytes=completed,total_bytes=total,percent=100)
    return {'requested_bytes':total,'application_bytes':completed,'directions':measured,
            'actual_tx_bytes':max(0,after[0]-before[0]),'actual_rx_bytes':max(0,after[1]-before[1]),
            'direction':spec.get('transfer_direction','download'),'session_duration_secs':float(spec['seconds'])}


def probe(spec, cancelled):
    engine = spec.get('engine', 'freeradius')
    user = wc_radius_config.model(engine)['users'][spec['user']]
    settings = wc_radius_settings.configured(engine)
    secret = (wc_radius.DATA / 'localhost-secret').read_text().strip()
    with tempfile.TemporaryDirectory(prefix='wc-radius-probe-') as temp:
        path = Path(temp) / 'secret'; path.write_text(secret); path.chmod(0o600)
        packet = 'User-Name = "' + wc_radius_config.name(spec['user']) + '"\nUser-Password = "' + wc_radius_config.secret(user['password']) + '"\nMessage-Authenticator = 0x00\n'
        process = subprocess.Popen(['radclient', '-r', '1', '-t', '3', '-S', str(path), '127.0.0.1:' + str(settings['auth_port']), 'auth'],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            output, _ = process.communicate(packet.encode(), timeout=min(10, spec['seconds']))
            text = output.decode(errors='replace')
            return {'outcome': 'accept' if 'Access-Accept' in text else 'reject' if 'Access-Reject' in text else 'no-reply', 'exit_code': process.returncode}
        finally:
            _stop(process)


def execute(job, principal, cancelled):
    spec = dict(job['spec']); identifier = job['id']
    import wc_radius_inputs, wc_radius_progress as progress
    private = wc_radius_inputs.read(spec['input_id'],principal) if spec.get('input_id') else {}
    progress.write(identifier,'Preparing')
    validate(principal, spec)
    directory = wc_results.TOOLS / 'radius' / identifier
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    wc_radius.DATA.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wc_results.create('radius', {'automation_id': identifier, 'caller': job['principal'], **spec}, 'running', identifier=identifier)
        if spec['kind'] == 'radius-probe':
            if spec.get('target'):
                import wc_radius_probe
                return wc_radius_probe.run(spec,private,principal,cancelled)
            if not wc_radius.status()[spec['engine']]['active']:
                raise ValueError('Start the selected engine before running a probe')
            return probe(spec, cancelled)
        transfer = None
        ports = spec.get('ports', [])
        if spec['kind'] == 'radius-analyze':
            source, _ = wc_results.artifact(spec['artifact_id'])
            capture = directory / 'capture.pcap'
            shutil.copyfile(source, capture, follow_symlinks=False)
        else:
            resources = ['tool-radius']
            if spec.get('mode', 'passive') != 'passive':
                import wc_capabilities
                radio = next(r for r in wc_capabilities.radio_inventory() if spec['wifi_interface'] in r['interfaces'])
                resources += [radio['resource'], 'network']
            lease = wc_resources.call({'op':'acquire', 'resources': resources, 'owner':'RADIUS test', 'job':'radius'})
            wc_resources.call({'op':'attach', 'token':lease['token']})
            try:
                capture = directory / 'capture.pcap'
                tls = spec.get('mode', 'passive') != 'passive'
                with wc_time.readiness_lease() if tls else nullcontext():
                    if tls and not wc_radius.status()[spec['engine']]['active']:
                        raise ValueError('Start the selected RADIUS engine before a Wi-Fi test')
                    from wc_capture import capture_output
                    with tempfile.TemporaryDirectory(prefix='wc-radius-live-') as scratch, capture_output(directory) as (spool, account):
                        settings = wc_radius_settings.configured(spec['engine'])
                        ports = sorted(set([settings['auth_port'], settings['acct_port'], settings['radsec_port'], *spec.get('ports', [])]))
                        filter = '(udp or tcp) and (' + ' or '.join('port ' + str(p) for p in ports) + ')'
                        process = subprocess.Popen(['tcpdump','-i',spec['interface'],'-s','0','-U','-w',str(spool/'capture.pcap'),'-Z',account,filter], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                        try:
                            test_started = time.monotonic()
                            with _radio(spec, Path(scratch), cancelled, identifier, private) as radio_process:
                                progress.write(identifier,'Capturing')
                                deadline = time.monotonic() + spec['seconds']
                                while time.monotonic() < deadline and not cancelled():
                                    if process.poll() is not None or radio_process and radio_process.poll() is not None:
                                        raise ValueError('A test process exited unexpectedly')
                                    if (spool/'capture.pcap').exists() and (spool/'capture.pcap').stat().st_size >= analysis.MAX_CAPTURE - 1024*1024:
                                        raise ValueError('Capture reached its size limit; reduce test duration')
                                    if spec.get('transfer_target') and transfer is None:
                                        def bounded_cancel():
                                            if (spool/'capture.pcap').exists() and (spool/'capture.pcap').stat().st_size>=analysis.MAX_CAPTURE-1024*1024:
                                                raise ValueError('Capture reached its size limit')
                                            return cancelled() or process.poll() is not None
                                        transfer = _transfer(spec, principal, spec['wifi_interface'], bounded_cancel, identifier)
                                    time.sleep(.1)
                            if transfer:
                                transfer['session_duration_secs'] = time.monotonic() - test_started
                            if not cancelled():
                                time.sleep(2)  # Allow the NAS Stop after supplicant/hostapd cleanup.
                        finally:
                            _stop(process)
            finally:
                wc_resources.call({'op':'finish', 'token':lease['token']})
        if cancelled():
            raise InterruptedError('RADIUS test cancelled')
        request = {'op':'analyze','capture':str(capture),'test_dir':str(analysis.tests_dir()),'ports':ports,'categories':spec.get('categories', [])}
        if transfer:
            request['transfer'] = transfer
            request['transfer_user'] = private.get('username') or spec['user']
        progress.write(identifier,'Analyzing capture')
        result = analysis.worker(request, cancelled, timeout=min(120, spec['seconds']) if spec['kind'] == 'radius-analyze' else 120, private=private)
        return wc_radius_reports.save(identifier, directory, result)

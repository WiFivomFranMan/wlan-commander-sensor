"""Commander RADIUS CLI, including legacy analyze flag compatibility."""
import argparse
import json
from pathlib import Path
import sys
import tempfile


def main(argv=None):
    parser=argparse.ArgumentParser(prog='wc-radius')
    commands=parser.add_subparsers(dest='command',required=True)
    analyze=commands.add_parser('analyze');analyze.add_argument('pcap',type=Path)
    analyze.add_argument('--markers',default='auth,acct,openroaming,radsec');analyze.add_argument('--extra-ports',default='')
    analyze.add_argument('--output',type=Path);analyze.add_argument('--pdf',type=Path);analyze.add_argument('--failures-only',action='store_true')
    analyze.add_argument('--test-dir',default='');analyze.add_argument('--shared-secret-file',type=Path);analyze.add_argument('--tls-keylog',type=Path)
    certs=commands.add_parser('certs');certs.add_argument('action',choices=['list','generate'])
    certs.add_argument('--common-name',default='Commander RADIUS Test CA');certs.add_argument('--server-name',default='radius.test')
    certs.add_argument('--replace',action='store_true')
    capture=commands.add_parser('capture');capture.add_argument('--url',required=True);capture.add_argument('--token-file',type=Path,required=True)
    capture.add_argument('--ca-file',type=Path,required=True);capture.add_argument('--radius-iface',required=True);capture.add_argument('--wlan-iface')
    capture.add_argument('--ssid');capture.add_argument('--user');capture.add_argument('--dwell',type=int,default=90)
    capture.add_argument('--mode',choices=['passive','sta'],default='passive');capture.add_argument('--output',type=Path)
    capture.add_argument('--markers',default='auth,acct,openroaming,radsec');capture.add_argument('--server-names',default='radius.test')
    args=parser.parse_args(argv)
    try:
        if args.command=='analyze':
            import wc_radius_analysis as analysis
            private={}
            for path,key in [(args.shared_secret_file,'shared_secret'),(args.tls_keylog,'tls_keylog')]:
                if path:
                    if path.stat().st_size>1024*1024:raise ValueError('Private file exceeds 1 MiB')
                    private[key]=path.read_text().strip()
            result=analysis.worker({'op':'analyze','capture':str(args.pcap),'categories':args.markers.split(','),
                                    'ports':[int(p) for p in args.extra_ports.split(',') if p], 'test_dir':args.test_dir},private=private)
            if args.output:args.output.write_text(json.dumps(result,indent=2)+'\n')
            if args.pdf:
                from wc_radius_reports import save
                with tempfile.TemporaryDirectory(prefix='wc-radius-export-') as directory:
                    save('local',Path(directory),result,register=False)
                    args.pdf.write_bytes((Path(directory)/'report.pdf').read_bytes())
            print('Protocol diagnostics: '+result['diagnostic_verdict'])
            for rule in result['native']['rules']:
                if not args.failures_only or rule['result'] in ('FAIL','WARN'):
                    print(rule['result']+' '+rule['id']+' '+rule['title'])
            return 1 if result['diagnostic_verdict']=='NON_COMPLIANT' else 3 if result['diagnostic_verdict']=='INCONCLUSIVE' else 0
        if args.command=='certs':
            import wc_radius_pki as pki
            result=pki.listing() if args.action=='list' else pki.regenerate_all(args.common_name,args.server_name,args.replace)
            print(json.dumps(result,indent=2));return 0
        from urllib.parse import urlsplit
        address=urlsplit(args.url)
        if address.scheme!='https' or not address.hostname or address.username or address.password or address.query or address.fragment or address.path not in ('','/'):
            raise ValueError('Use the sensor HTTPS origin URL and its trusted CA file')
        if args.token_file.stat().st_size>4096:
            raise ValueError('Token file exceeds its size limit')
        if args.mode=='sta' and not all((args.ssid,args.wlan_iface,args.user)):
            raise ValueError('STA capture needs --ssid, --wlan-iface and --user')
        import httpx,time,uuid
        with httpx.Client(base_url=args.url.rstrip('/')+'/api/v2/commander',verify=str(args.ca_file),headers={'Authorization':'Bearer '+args.token_file.read_text().strip()},timeout=30) as client:
            spec={'kind':'radius-live','engine':'freeradius','seconds':args.dwell,'interface':args.radius_iface,'mode':args.mode,
                  'categories':args.markers.split(',')}
            if args.mode=='sta':spec.update(wifi_interface=args.wlan_iface,ssid=args.ssid,user=args.user,server_names=args.server_names.split(','))
            response=client.post('/radius/runs',json={'request_id':str(uuid.uuid4()),**spec});response.raise_for_status();job=response.json()
            print('Job: '+job['id']);deadline=time.monotonic()+args.dwell+300
            try:
                while time.monotonic()<deadline:
                    response=client.get('/integrations/jobs/'+job['id']);response.raise_for_status();job=response.json()
                    if job['state'] in ('completed','failed','cancelled','interrupted'):break
                    time.sleep(1)
                else:
                    client.delete('/integrations/jobs/'+job['id']).raise_for_status();raise ValueError('Job deadline reached; stop requested')
            except KeyboardInterrupt:
                client.delete('/integrations/jobs/'+job['id']).raise_for_status();return 130
            report=client.get('/radius/reports/'+job['id']);report.raise_for_status();data=report.json()
            if args.output:args.output.write_text(json.dumps(data,indent=2)+'\n')
            verdict=(data.get('result') or {}).get('diagnostic_verdict')
            print(job['state']+(' · '+verdict if verdict else ''))
            return 1 if job['state']!='completed' or verdict=='NON_COMPLIANT' else 3 if verdict=='INCONCLUSIVE' else 0
    except (ValueError,OSError) as error:
        print(str(error),file=sys.stderr);return 2
    except Exception as error:
        if type(error).__module__.startswith('httpx'):
            print('RADIUS API request failed ('+type(error).__name__+'); verify the HTTPS origin, trust and token grants',file=sys.stderr);return 2
        raise


if __name__=='__main__':sys.exit(main())

"""Bounded remote radclient workbench; packet secrets stay out of jobs/logs."""
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time


def validate(spec, private, principal):
    if spec.get('packet_type','auth') not in ('auth','acct','status','coa','disconnect'):
        raise ValueError('Unsupported RADIUS packet type')
    if not private.get('shared_secret') or not 1<=len(private['shared_secret'])<=128:
        raise ValueError('Supply a private shared secret')
    attributes = private.get('attributes','')
    if not attributes.strip() or len(attributes.encode())>65536:
        raise ValueError('Supply at most 64 KiB of RADIUS attributes')
    for line in attributes.splitlines():
        if line.strip() and not line.lstrip().startswith('#') and not re.fullmatch(r'\s*[A-Za-z][A-Za-z0-9_.:-]*\s*(?:=|:=|\+=|-=|==)\s*\S.*',line):
            raise ValueError('Use one RADIUS attribute assignment per line')
    import wc_integrations
    if principal['kind']=='browser':
        import ipaddress
        try:
            address=ipaddress.ip_address(spec['target'])
            if address.is_loopback:
                return str(address)
        except ValueError:
            pass
    return wc_integrations.resolve_target(spec['target'], principal['networks'] if principal['kind']=='integration' else ['0.0.0.0/0','::/0'])


def run(spec, private, principal, cancelled):
    target = validate(spec,private,principal)
    target = ('['+target+']' if ':' in target else target)+':'+str(spec.get('target_port',1812))
    with tempfile.TemporaryDirectory(prefix='wc-radius-packet-') as temp, tempfile.TemporaryFile() as output:
        secret = Path(temp)/'secret'; secret.write_text(private['shared_secret']); secret.chmod(0o600)
        packet = Path(temp)/'packet'; packet.write_text(private['attributes']+'\n'); packet.chmod(0o600)
        with packet.open('rb') as incoming:
            process = subprocess.Popen(['radclient','-x','-r','1','-t','3','-S',str(secret),target,spec.get('packet_type','auth')],
                                       stdin=incoming,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
            try:
                deadline = time.monotonic()+min(30,spec['seconds'])
                while process.poll() is None:
                    if cancelled():
                        raise InterruptedError('Packet probe cancelled')
                    if time.monotonic()>deadline or os.fstat(output.fileno()).st_size>1024*1024:
                        raise ValueError('Packet probe exceeded its time/output limit')
                    time.sleep(.05)
                output.seek(0); text=output.read(65536).decode(errors='replace')
                # Debug sent-packet dumps may contain passwords. Keep only replies.
                replies=[]; capture=False
                for line in text.splitlines():
                    if line.startswith('Sent '):capture=False
                    if line.startswith('Received '):capture=True
                    if capture:replies.append(line)
                reply='\n'.join(replies)
                credentials=[private['shared_secret'],private.get('password','')]
                for line in private['attributes'].splitlines():
                    if re.match(r'(?i)\s*[^=]*(?:password|secret|private.key)[^=]*=',line):
                        value=line.split('=',1)[1].strip().strip('\"\'')
                        if value:credentials.append(value)
                for value in credentials:
                    if value:reply=reply.replace(value,'[redacted]')
                reply=re.sub(r'(?im)(.*(?:password|secret|private.key)\s*[:=]).*',r'\1 [redacted]',reply)
                return {'outcome':'reply' if replies else 'no-reply','exit_code':process.returncode,
                        'packet_type':spec.get('packet_type','auth'),'output':reply or 'No RADIUS response received. Check the target, secret, packet attributes and reachability.'}
            finally:
                try:
                    os.killpg(process.pid,signal.SIGTERM);process.wait(timeout=3)
                except ProcessLookupError:pass
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=3)

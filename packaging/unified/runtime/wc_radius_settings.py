"""Validated FreeRADIUS 3 adapter; never use the legacy application's v4 syntax."""
from contextlib import nullcontext
import fcntl
import ipaddress
import json
from pathlib import Path
import re
import subprocess

import wc_radius
import wc_radius_config as users
import wc_time

DEFAULTS = {'auth_port': 1812, 'acct_port': 1813, 'interim_interval': 30, 'eap_enabled': False,
            'default_eap_type': 'ttls', 'radsec_enabled': False, 'radsec_port': 2083,
            'proxy_enabled': False, 'proxy_host': '', 'proxy_port': 1812, 'proxy_realm': '', 'proxy_use_radsec': False,
            'proxy_server_name': ''}
FILES = {'clients': 'clients.conf', 'users': 'mods-config/files/authorize', 'eap': 'mods-enabled/eap',
         'site': 'sites-enabled/default', 'inner': 'sites-enabled/wc-inner', 'proxy': 'proxy.conf'}


def configured(engine):
    if engine not in wc_radius.ENGINES:
        raise ValueError('Unknown engine')
    path = wc_radius.DATA / engine / 'commander-settings.json'
    return {**DEFAULTS, **(json.loads(path.read_text()) if path.is_file() else {})}


def public(engine):
    value = configured(engine)
    value.pop('proxy_secret', None)
    value['proxy_secret_set'] = bool(configured(engine).get('proxy_secret'))
    return value


def _checked(value, previous):
    if set(value) - set(DEFAULTS) - {'proxy_secret'}:
        raise ValueError('Unsupported RADIUS settings')
    result = {**previous, **value}
    for key in ('eap_enabled', 'radsec_enabled', 'proxy_enabled', 'proxy_use_radsec'):
        if type(result[key]) is not bool:
            raise ValueError('Enabled settings must be boolean')
    for key in ('auth_port', 'acct_port', 'radsec_port', 'proxy_port'):
        if type(result[key]) is not int or not 1 <= result[key] <= 65535:
            raise ValueError('Use listener/upstream ports from 1–65535')
    if len({result[k] for k in ('auth_port', 'acct_port', 'radsec_port')}) != 3:
        raise ValueError('RADIUS listener ports must be distinct')
    if type(result['interim_interval']) is not int or not 10 <= result['interim_interval'] <= 86400:
        raise ValueError('Interim interval must be 10–86400 seconds')
    if result['default_eap_type'] not in ('ttls', 'tls', 'peap'):
        raise ValueError('Choose TTLS, TLS or PEAP')
    if result['proxy_enabled']:
        from wc_certificates import names_checked
        try:
            result['proxy_host'] = str(ipaddress.ip_address(result['proxy_host']))
        except ValueError:
            result['proxy_host'] = names_checked([result['proxy_host']])[0]
        result['proxy_realm'] = names_checked([result['proxy_realm']])[0]
        if result['proxy_use_radsec']:
            result['proxy_server_name'] = names_checked([result['proxy_server_name'] or result['proxy_host']])[0]
        if not result.get('proxy_secret') and not result['proxy_use_radsec']:
            raise ValueError('UDP proxy requires an explicit upstream secret')
        if result.get('proxy_secret'):
            users.secret(result['proxy_secret'])
    if result.get('proxy_secret') is None:
        result['proxy_secret'] = previous.get('proxy_secret', '')
    return result


def tls_policy(data):
    lines = ['# Managed by WLAN Commander', 'server wc-check-tls {', ' authorize {',
             '  update control { Auth-Type := Reject }']
    for username, user in data['users'].items():
        if user.get('method') != 'tls':
            continue
        lines += ['  if ("%{TLS-Client-Cert-Common-Name}" == "' + users.name(username) + '") {',
                  '   update control { Auth-Type := Accept }']
        attrs = user.get('reply_attributes', {})
        replies = ['Class += "' + users.attribute_text(v) + '"' for v in attrs.get('class', [])]
        if attrs.get('cui'):
            replies.append('Chargeable-User-Identity := "' + users.attribute_text(attrs['cui']) + '"')
        if attrs.get('vlan_id'):
            replies += ['Tunnel-Type := VLAN', 'Tunnel-Medium-Type := IEEE-802', 'Tunnel-Private-Group-Id := "' + str(attrs['vlan_id']) + '"']
        if replies:
            lines += ['   update reply {', *['    ' + v for v in replies], '   }']
        lines.append('  }')
    return '\n'.join([*lines, ' }', '}', ''])


def render(value, data):
    base = wc_radius.DATA / 'freeradius'
    auth = str(value['auth_port']); acct = str(value['acct_port'])
    # EAP and TLS identities are explicitly activated through this operation.
    lines = ['# Managed by WLAN Commander', 'server default {',
             ' listen { type = auth\n  ipaddr = *\n  port = ' + auth + '\n }',
             ' listen { type = acct\n  ipaddr = *\n  port = ' + acct + '\n }',
             ' authorize {', '  preprocess', '  files']
    if value['proxy_enabled']:
        lines.append('  suffix')
    if value['eap_enabled']:
        lines.append('  eap { ok = return }')
    lines += ['  pap', ' }', ' authenticate {', '  Auth-Type PAP { pap }']
    if value['eap_enabled']:
        lines.append('  eap')
    lines += [' }', ' preacct { preprocess\n  acct_unique }', ' accounting { detail }',
              ' post-auth { update reply { Acct-Interim-Interval := ' + str(value['interim_interval']) + ' } }', '}']
    result = {base / FILES['site']: '\n'.join(lines) + '\n', base / 'commander-settings.json': json.dumps(value) + '\n'}
    vendor_inner = base / 'sites-enabled/inner-tunnel'
    if vendor_inner.is_symlink() and vendor_inner.readlink() == Path('../sites-available/inner-tunnel'):
        # Managed EAP uses wc-inner; the sample listener also prevents disabling eap.
        result[vendor_inner] = None
    if value['eap_enabled']:
        pki = str(wc_radius.DATA / 'pki/live')
        result[base / FILES['eap']] = '''# Managed by WLAN Commander
eap {
 default_eap_type = %s
 timer_expire = 60
 ignore_unknown_eap_types = no
 max_sessions = 256
 tls-config wc-tls {
  private_key_file = %s/server-key.pem
  certificate_file = %s/server.pem
  ca_file = %s/ca.pem
  tls_min_version = "1.2"
  fragment_size = 1024
  cache { enable = no }
 }
 tls { tls = wc-tls
  virtual_server = wc-check-tls }
 ttls { tls = wc-tls
  default_eap_type = mschapv2
  copy_request_to_tunnel = yes
  use_tunneled_reply = yes
  virtual_server = wc-inner }
 peap { tls = wc-tls
  default_eap_type = mschapv2
  copy_request_to_tunnel = yes
  use_tunneled_reply = yes
  virtual_server = wc-inner }
 mschapv2 { }
 gtc { auth_type = PAP }
}
''' % (value['default_eap_type'], pki, pki, pki)
        result[base / FILES['inner']] = '''# Managed by WLAN Commander
server wc-inner {
 authorize {
  files
  mschap
  eap { ok = return }
  pap
 }
 authenticate {
  Auth-Type PAP { pap }
  Auth-Type mschap { mschap }
  eap
 }
}
'''
        result[base / 'sites-enabled/wc-check-tls'] = tls_policy(data)
    else:
        # Do not load the vendor default EAP module with unrelated sample certs.
        result[base / FILES['eap']] = None
        result[base / FILES['inner']] = None
        result[base / 'sites-enabled/wc-check-tls'] = None
    if value['radsec_enabled']:
        pki = str(wc_radius.DATA / 'pki/live')
        result[base / 'sites-enabled/wc-radsec'] = '''# Managed by WLAN Commander
server wc-radsec {
 listen {
  type = auth+acct
  ipaddr = *
  port = %s
  proto = tcp
  clients = wc-radsec-clients
  tls {
   private_key_file = %s/radsec-key.pem
   certificate_file = %s/radsec.pem
   ca_file = %s/ca.pem
   require_client_cert = yes
   tls_min_version = "1.2"
  }
 }
 authorize { files
  %s
  pap }
 authenticate { Auth-Type PAP { pap }
  %s
 }
 preacct { acct_unique }
 accounting { detail }
}
clients wc-radsec-clients {
%s
}
''' % (value['radsec_port'], pki, pki, pki, 'eap' if value['eap_enabled'] else '',
       'eap' if value['eap_enabled'] else '', ' client wc_localhost {\n  ipaddr = 127.0.0.1\n  secret = radsec\n  proto = tls\n }\n' + '\n'.join(' client wc_' + users.name(key) + ' {\n  ipaddr = ' + item['address'] + '\n  secret = radsec\n  proto = tls\n }' for key, item in data['clients'].items()))
    else:
        result[base / 'sites-enabled/wc-radsec'] = None
    # Dedicated include leaves operator proxy.conf text in place.
    include = '$INCLUDE wc-commander-proxy.conf\n'
    proxy_conf = base / 'proxy.conf'
    original = proxy_conf.read_text()
    result[proxy_conf] = original if include in original else original + '\n' + include
    proxy = '# Managed by WLAN Commander\n'
    if value['proxy_enabled']:
        proto = 'tcp' if value['proxy_use_radsec'] else 'udp'
        proxy += ('home_server wc-upstream {\n type = auth+acct\n ipaddr = ' + value['proxy_host'] + '\n port = ' + str(value['proxy_port']) +
                  '\n secret = "' + ('radsec' if value['proxy_use_radsec'] else value['proxy_secret']) + '"\n proto = ' + proto + '\n')
        if value['proxy_use_radsec']:
            pki = str(wc_radius.DATA / 'pki/live')
            proxy += ' tls {\n  private_key_file = ' + pki + '/radsec-key.pem\n  certificate_file = ' + pki + '/radsec.pem\n  ca_file = ' + pki + '/ca.pem\n  check_cert_cn = "' + value['proxy_server_name'] + '"\n }\n'
        proxy += '}\nhome_server_pool wc-upstream {\n type = fail-over\n home_server = wc-upstream\n}\nrealm ' + value['proxy_realm'] + ' {\n pool = wc-upstream\n nostrip\n}\n'
    result[base / 'wc-commander-proxy.conf'] = proxy
    return {path: text.replace('{ ', '{\n ').replace(' }', '\n }') if text is not None and path.suffix != '.json' else text for path, text in result.items()}


def update(engine, value):
    if engine != 'freeradius':
        raise ValueError('Managed EAP/RadSec/proxy configuration requires FreeRADIUS')
    from wc_identity import read_state
    if read_state().get('mode') != 'configured':
        raise ValueError('Claim the sensor before configuring RADIUS')
    wc_radius.initialize_fallback()
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = wc_radius.status()
        if state['conflict']:
            raise ValueError('Resolve the engine conflict first')
        value = _checked(value, configured(engine))
        tls = value['eap_enabled'] or value['radsec_enabled'] or value['proxy_enabled'] and value['proxy_use_radsec']
        with wc_time.readiness_lease() if tls else nullcontext():
            if tls:
                import wc_radius_pki as pki
                for identity in ('ca', 'server') if not value['radsec_enabled'] and not value['proxy_use_radsec'] else ('ca', 'server', 'radsec'):
                    if pki.inspect(identity)['status'] not in ('valid', 'expiring'):
                        raise ValueError('Generate valid RADIUS certificates before enabling EAP/RadSec')
            users.commit(engine, render(value, users.model(engine)), state[engine]['active'])
    return public(engine)


# What FreeRADIUS and hostapd write about a sign-in: an attribute, a quoted word, or [name/password].
SECRETS = (
    (re.compile(r'(?im)(.*(?:password|passphrase|psk|secret|private.key|authorization|MPPE-(?:Send|Recv)-Key|EAP-E?MSK'
                r'|MS-CHAP2?-(?:Response|Success))(?::\d+)?\s*[:=]).*'), r'\1 [redacted]'),
    (re.compile(r'(?i)\b((?:password|passphrase|secret)\s+)"[^"\n]*"'), r'\1[redacted]'),
    (re.compile(r'(?m)(Login (?:OK|incorrect)\b.*?\[[^/\n]*/)(?!<via ).*(\] \()'), r'\1[redacted]\2'),
)


def logs(engine):
    if engine not in wc_radius.ENGINES:
        raise ValueError('Unknown engine')
    output = subprocess.run(['journalctl', '-u', wc_radius.ENGINES[engine][1], '-n', '150', '--no-pager', '-o', 'short-iso'],
                            capture_output=True, text=True, check=True, timeout=10).stdout
    # Vendor debug logs can contain passwords: redact known managed secrets and common forms.
    for item in users.model(engine)['users'].values():
        if item.get('password'):
            output = output.replace(item['password'], '[redacted]')
    for item in users.model(engine)['clients'].values():
        output = output.replace(item['secret'], '[redacted]')
    secret = configured(engine).get('proxy_secret')
    if secret:
        output = output.replace(secret, '[redacted]')
    output = re.sub(r'-----BEGIN[^-]*PRIVATE KEY-----.*?-----END[^-]*PRIVATE KEY-----', '[redacted private key]', output, flags=re.S)
    for pattern, kept in SECRETS:
        output = pattern.sub(kept, output)
    return {'engine': engine, 'output': output[-65536:]}


def configuration(engine, key, content=None):
    if engine != 'freeradius' or key not in FILES:
        raise ValueError('Choose a supported FreeRADIUS configuration file')
    path = wc_radius.DATA / engine / FILES[key]
    if content is None:
        text = path.read_text() if path.exists() else ''
        # Editing secrets requires an explicit export grant at the API boundary.
        return {'key': key, 'content': text, 'max_bytes': 65536}
    if not isinstance(content, str) or len(content.encode()) > 65536 or '\0' in content:
        raise ValueError('Configuration must be at most 64 KiB of text')
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        users.commit(engine, {path: content}, wc_radius.status()[engine]['active'])
    return {'saved': key}

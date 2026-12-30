"""Commander Wi-Fi enrollment exports, with real trust and identity linkage.

Workflow derived from RADIUS-Compliance's profile builder; serializers replace
its string interpolation and keep Android's manual enrollment boundary explicit.
"""
import base64
import hashlib
import io
import json
import plistlib
import re
import uuid
import zipfile
from xml.etree import ElementTree as ET

import wc_radius_pki as pki
import wc_time


def _uuid():
    return str(uuid.uuid4()).upper()


def generate(value):
    from cryptography.hazmat.primitives import serialization
    from wc_radius_config import model, name
    platform = value.get('platform')
    if platform not in ('ios', 'windows', 'android'):
        raise ValueError('Choose ios, windows or android')
    ssid = value.get('ssid', '')
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or any(ord(c) < 32 for c in ssid):
        raise ValueError('SSID must contain 1–32 UTF-8 bytes without control characters')
    method = value.get('method', 'ttls')
    if method not in ('tls', 'ttls', 'peap'):
        raise ValueError('Choose TLS, TTLS or PEAP')
    inner = value.get('inner_method', 'mschapv2')
    if inner not in ('mschapv2', 'pap', 'gtc') or method == 'peap' and inner != 'mschapv2':
        raise ValueError('Unsupported inner authentication method')
    security = value.get('security', 'wpa2-enterprise')
    if security not in ('wpa2-enterprise', 'wpa3-enterprise'):
        raise ValueError('Choose WPA2-Enterprise or WPA3-Enterprise')
    names = value.get('server_names', [])
    from wc_certificates import names_checked
    names = names_checked(names)
    username, password = value.get('username'), value.get('password')
    if value.get('linked_user'):
        username = name(value['linked_user'])
        user = model(value.get('engine', 'freeradius'))['users'].get(username)
        if not user:
            raise ValueError('Linked user not found')
        method, password = user.get('method', 'pap'), user.get('password')
        if method == 'pap':
            raise ValueError('PAP-only users need an EAP method before Wi-Fi enrollment')
    if method == 'peap' and inner != 'mschapv2':
        raise ValueError('PEAP enrollment requires MSCHAPv2')
    if username is not None and (not isinstance(username, str) or len(username) > 128 or any(ord(c) < 32 for c in username)):
        raise ValueError('Invalid username')
    if method != 'tls' and (not username or not password):
        raise ValueError('Password-based enrollment requires a username and password')
    outer = value.get('anonymous_identity', '')
    if not isinstance(outer, str) or len(outer) > 128 or any(ord(c) < 32 for c in outer):
        raise ValueError('Invalid anonymous identity')
    passpoint = value.get('passpoint') or {}
    if not isinstance(passpoint, dict) or set(passpoint) - {'enabled', 'operator_name', 'domain', 'roaming_ois', 'nai_realm', 'mcc_mnc'}:
        raise ValueError('Unsupported Passpoint settings')
    if passpoint.get('enabled'):
        names_checked([passpoint.get('domain', '')])
        for key in ('operator_name', 'nai_realm'):
            text = passpoint.get(key, '')
            if not isinstance(text, str) or len(text) > 253 or any(ord(c) < 32 for c in text):
                raise ValueError('Invalid Passpoint text')
        if len(passpoint.get('roaming_ois', [])) > 16 or any(not re.fullmatch(r'(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{10})', oi) for oi in passpoint.get('roaming_ois', [])):
            raise ValueError('Roaming OIs must be 3 or 5 bytes in hexadecimal')
        if len(passpoint.get('mcc_mnc', [])) > 16 or any(not re.fullmatch(r'[0-9]{5,6}', code) for code in passpoint.get('mcc_mnc', [])):
            raise ValueError('MCC/MNC values must contain 5 or 6 digits')
    if platform == 'ios' and method == 'ttls' and inner == 'gtc':
        raise ValueError('Apple TTLS-GTC enrollment is not verified; choose PAP or MSCHAPv2')
    with pki.locked(), wc_time.readiness_lease():
        current = pki.directory()
        if current is None:
            raise ValueError('Create the RADIUS CA before enrollment')
        ca = pki._load(current / 'ca.pem')
        if pki.inspect('ca')['status'] not in ('valid', 'expiring'):
            raise ValueError('A currently valid CA is required')
        ca_der = ca.public_bytes(serialization.Encoding.DER)
        ca_pem = ca.public_bytes(serialization.Encoding.PEM)
        identity = None
        package_password = value.get('package_password')
        if method == 'tls':
            if not username:
                raise ValueError('EAP-TLS requires a named client identity')
            cert_id = pki.user_id(username)
            if pki.inspect(cert_id)['status'] not in ('valid', 'expiring'):
                raise ValueError('Generate a valid client certificate for this user first')
            identity, _, _ = pki.export(cert_id, 'p12', package_password)
        if platform == 'ios':
            result = _apple(ssid, method, inner, security, names, username, password, outer,
                            bool(value.get('hidden')), passpoint, ca_der, identity, package_password)
            return result, 'commander-wifi.mobileconfig', 'application/x-apple-aspen-config'
        if platform == 'windows':
            profile = _windows(ssid, method, inner, security, names, bool(value.get('hidden')), passpoint, ca_der, outer)
            instructions = ('Import ca.cer into Trusted Root Certification Authorities.\n'
                            'For EAP-TLS import identity.p12 into the current user certificate store using the package password.\n'
                            'Run: netsh wlan add profile filename="wifi.xml" user=current\n'
                            'For PEAP/TTLS, enter your Wi-Fi credentials when Windows prompts.\n')
            files = {'wifi.xml': profile, 'ca.cer': ca_der, 'README.txt': instructions.encode()}
            if identity:
                files['identity.p12'] = identity
            return _zip(files), 'commander-windows-wifi.zip', 'application/zip'
        setup = {'ssid': ssid, 'security': security, 'eap_method': method, 'phase2': inner,
                 'identity': username, 'anonymous_identity': outer, 'domain_suffix_match': names,
                 'ca_certificate': 'ca.pem', 'client_identity': 'identity.p12' if identity else None,
                 'passpoint': passpoint, 'instructions': [
                     'Install ca.pem as a Wi-Fi CA certificate, then select it in the enterprise Wi-Fi settings.',
                     'Require the listed server domain names; do not disable certificate validation.',
                     'Select the EAP and phase-2 methods shown here and enter your Wi-Fi password on the device.',
                     'For EAP-TLS import identity.p12 with its package password and select that user certificate.',
                     'This package provides setup instructions; it does not automatically enroll Android.']}
        files = {'setup.json': json.dumps(setup, indent=2).encode(), 'ca.pem': ca_pem}
        if identity:
            files['identity.p12'] = identity
        return _zip(files), 'commander-android-wifi.zip', 'application/zip'


def _payload(kind, label):
    identity = _uuid()
    return {'PayloadType': kind, 'PayloadVersion': 1, 'PayloadIdentifier': 'com.wlancommander.radius.' + identity,
            'PayloadUUID': identity, 'PayloadDisplayName': label, 'PayloadOrganization': 'WLAN Commander'}


def _apple(ssid, method, inner, security, names, username, password, outer, hidden, passpoint, ca, identity, package_password):
    root = _payload('Configuration', 'Commander Wi-Fi · ' + ssid)
    trust = {**_payload('com.apple.security.root', 'Commander RADIUS CA'), 'PayloadContent': ca}
    eap = {'AcceptEAPTypes': [{'tls': 13, 'ttls': 21, 'peap': 25}[method]],
           'PayloadCertificateAnchorUUID': [trust['PayloadUUID']], 'TLSTrustedServerNames': names,
           'TLSAllowTrustExceptions': False, 'TLSMinimumVersion': '1.2'}
    if username:
        eap['UserName'] = username
    if outer:
        eap['OuterIdentity'] = outer
    if method != 'tls':
        eap['UserPassword'] = password
    if method == 'ttls':
        eap['TTLSInnerAuthentication'] = {'pap': 'PAP', 'mschapv2': 'MSCHAPv2', 'gtc': 'EAP-GTC'}[inner]
    wifi = {**_payload('com.apple.wifi.managed', ssid), 'SSID_STR': ssid,
            'EncryptionType': 'WPA3' if security == 'wpa3-enterprise' else 'WPA',
            'HIDDEN_NETWORK': hidden, 'AutoJoin': True, 'EAPClientConfiguration': eap}
    content = [trust, wifi]
    if identity:
        client = {**_payload('com.apple.security.pkcs12', 'Commander client identity'),
                  'PayloadContent': identity, 'Password': package_password}
        wifi['PayloadCertificateUUID'] = client['PayloadUUID']
        content.append(client)
    if passpoint.get('enabled'):
        wifi.update(IsHotspot=True, DomainName=passpoint['domain'],
                    DisplayedOperatorName=passpoint.get('operator_name') or passpoint['domain'],
                    RoamingConsortiumOIs=passpoint.get('roaming_ois', []),
                    NAIRealmNames=[passpoint['nai_realm']] if passpoint.get('nai_realm') else [],
                    MCCAndMNCs=passpoint.get('mcc_mnc', []))
    root['PayloadContent'] = content
    return plistlib.dumps(root, fmt=plistlib.FMT_XML)


def _windows(ssid, method, inner, security, names, hidden, passpoint, ca, outer):
    # Windows uses distinct schemas for TLS, PEAP, and TTLS; never label SAE enterprise.
    ns = 'http://www.microsoft.com/networking/WLAN/profile/v1'
    eapns = 'http://www.microsoft.com/provisioning/EapHostConfig'
    common = 'http://www.microsoft.com/provisioning/EapCommon'
    base = 'http://www.microsoft.com/provisioning/BaseEapConnectionPropertiesV1'
    schema = {'tls': 'EapTlsConnectionPropertiesV1', 'peap': 'MsPeapConnectionPropertiesV1', 'ttls': 'EapTtlsConnectionPropertiesV1'}[method]
    props = 'http://www.microsoft.com/provisioning/' + schema
    def add(parent, name, text=None, namespace=ns):
        node = ET.SubElement(parent, '{' + namespace + '}' + name)
        if text is not None:
            node.text = str(text)
        return node
    profile = ET.Element('{' + ns + '}WLANProfile')
    add(profile, 'name', ssid)
    config = add(profile, 'SSIDConfig')
    ss = add(config, 'SSID'); add(ss, 'name', ssid); add(config, 'nonBroadcast', str(hidden).lower())
    add(profile, 'connectionType', 'ESS'); add(profile, 'connectionMode', 'auto')
    security_node = add(add(profile, 'MSM'), 'security')
    auth = add(security_node, 'authEncryption')
    add(auth, 'authentication', 'WPA3ENT' if security == 'wpa3-enterprise' else 'WPA2')
    add(auth, 'encryption', 'AES'); add(auth, 'useOneX', 'true')
    one = add(security_node, 'OneX', namespace='http://www.microsoft.com/networking/OneX/v1')
    add(one, 'authMode', 'user', namespace='http://www.microsoft.com/networking/OneX/v1')
    host = add(add(one, 'EAPConfig', namespace='http://www.microsoft.com/networking/OneX/v1'), 'EapHostConfig', namespace=eapns)
    eapmethod = add(host, 'EapMethod', namespace=eapns)
    number = {'tls': 13, 'peap': 25, 'ttls': 21}[method]
    add(eapmethod, 'Type', number, common); add(eapmethod, 'VendorId', 0, common); add(eapmethod, 'VendorType', 0, common); add(eapmethod, 'AuthorId', 311 if method == 'ttls' else 0, common)
    configuration = add(host, 'Config', namespace=eapns)
    # TTLS's Microsoft schema has its own EapTtls root rather than BaseEap/Eap.
    if method == 'ttls':
        eap = add(configuration, 'eapTtls', namespace=props)
        validation = add(eap, 'ServerValidation', namespace=props)
        add(validation, 'ServerNames', ';'.join(names), props)
        add(validation, 'TrustedRootCAHashes', hashlib.sha1(ca).hexdigest(), props)
        add(validation, 'DisablePrompt', 'true', props)
        phase = add(eap, 'Phase2Authentication', namespace=props)
        add(phase, {'pap': 'PAPAuthentication', 'mschapv2': 'MSCHAPv2Authentication', 'gtc': 'EAPAuthentication'}[inner], namespace=props)
        if inner == 'gtc':
            raise ValueError('Windows TTLS-GTC needs an installed EAP provider; choose PAP or MSCHAPv2')
        if outer:
            phase1 = add(eap, 'Phase1Identity', namespace=props)
            add(phase1, 'IdentityPrivacy', 'true', props)
            add(phase1, 'AnonymousIdentity', outer, props)
    else:
        eap = add(configuration, 'Eap', namespace=base)
        add(eap, 'Type', number, base)
        details = add(eap, 'EapType', namespace=props)
        if method == 'tls':
            source = add(details, 'CredentialsSource', namespace=props)
            store = add(source, 'CertificateStore', namespace=props)
            add(store, 'SimpleCertSelection', 'true', props)
        validation = add(details, 'ServerValidation', namespace=props)
        add(validation, 'DisableUserPromptForServerValidation', 'true', props)
        add(validation, 'ServerNames', ';'.join(names), props)
        add(validation, 'TrustedRootCA', hashlib.sha1(ca).hexdigest(), props)
        if method == 'peap':
            add(details, 'FastReconnect', 'true', props)
            add(details, 'InnerEapOptional', 'false', props)
            inner_eap = add(details, 'Eap', namespace=base)
            add(inner_eap, 'Type', 26, base)
            mschap = 'http://www.microsoft.com/provisioning/MsChapV2ConnectionPropertiesV1'
            add(add(inner_eap, 'EapType', namespace=mschap), 'UseWinLogonCredentials', 'false', mschap)
    if passpoint.get('enabled'):
        hsns = 'http://www.microsoft.com/networking/WLAN/Hotspot2/v1'
        hotspot = add(profile, 'Hotspot2', namespace=hsns)
        add(hotspot, 'DomainName', passpoint['domain'], hsns)
        if passpoint.get('nai_realm'):
            realms = add(hotspot, 'NAIRealm', namespace=hsns)
            add(realms, 'name', passpoint['nai_realm'], hsns)
        if passpoint.get('roaming_ois'):
            consortium = add(hotspot, 'RoamingConsortium', namespace=hsns)
            for oi in passpoint['roaming_ois']:
                add(consortium, 'OUI', oi, hsns)
    return ET.tostring(profile, encoding='utf-8', xml_declaration=True)


def _zip(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()

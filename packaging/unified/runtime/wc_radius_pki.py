"""Commander RADIUS PKI. Separate from HTTPS identity; versioned activation."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil

import wc_radius
import wc_time
from wc_identity import atomic

TYPES = ('ca', 'server', 'client', 'radsec')


def root():
    return wc_radius.DATA / 'pki'


def identifier(value):
    if value in TYPES:
        return value
    if isinstance(value, str) and re.fullmatch(r'user-[0-9a-f]{64}', value):
        return value
    raise ValueError('Unknown certificate identity')


def user_id(username):
    from wc_radius_config import name
    return 'user-' + hashlib.sha256(name(username).encode()).hexdigest()


@contextmanager
def locked():
    root().mkdir(parents=True, exist_ok=True, mode=0o750)
    with (wc_radius.DATA / '.control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def directory():
    live = root() / 'live'
    if not live.is_symlink() or not live.resolve().is_relative_to((root() / 'versions').resolve()):
        return None
    return live.resolve()


def _load(path):
    from cryptography import x509
    return x509.load_pem_x509_certificate(path.read_bytes())


def inspect(cert_id):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID
    identifier(cert_id)
    current = directory()
    value = {'id': cert_id, 'status': 'missing', 'key_exists': False}
    if current is None or not (current / (cert_id + '.pem')).exists():
        return value
    try:
        cert = _load(current / (cert_id + '.pem'))
        now = datetime.now(timezone.utc)
        ready = wc_time.snapshot().get('certificate_ready') is True
        value.update(subject=cert.subject.rfc4514_string(), issuer=cert.issuer.rfc4514_string(),
                     common_name=cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value,
                     serial=str(cert.serial_number), not_before=cert.not_valid_before_utc.isoformat(),
                     not_after=cert.not_valid_after_utc.isoformat(),
                     days_remaining=(cert.not_valid_after_utc - now).days if ready else None,
                     fingerprint_sha256=cert.fingerprint(hashes.SHA256()).hex(),
                     key_exists=(current / (cert_id + '-key.pem')).is_file(),
                     status='time-unverified' if not ready else 'expired' if now > cert.not_valid_after_utc else
                     'not-yet-valid' if now < cert.not_valid_before_utc else
                     'expiring' if cert.not_valid_after_utc - now < timedelta(days=30) else 'valid')
        from cryptography.hazmat.primitives import serialization
        public = cert.public_key()
        def extension(kind, default):
            try:
                return cert.extensions.get_extension_for_class(kind).value
            except x509.ExtensionNotFound:
                return default
        san = extension(x509.SubjectAlternativeName, None)
        basic = extension(x509.BasicConstraints, None)
        value.update(key_algorithm=type(public).__name__.lstrip('_'), key_bits=getattr(public,'key_size',None),
                     signature_algorithm=cert.signature_algorithm_oid.dotted_string,
                     dns_names=san.get_values_for_type(x509.DNSName) if san else [],
                     ip_addresses=[str(ip) for ip in san.get_values_for_type(x509.IPAddress)] if san else [],
                     extended_key_usage=[oid.dotted_string for oid in extension(x509.ExtendedKeyUsage, [])],
                     is_ca=bool(basic and basic.ca), self_issued=cert.subject==cert.issuer,
                     pem=cert.public_bytes(serialization.Encoding.PEM).decode())
        value['issues'] = []
        if value['status']!='valid':
            value['issues'].append({'issue':value['status'], 'remediation':'Verify the clock, validity period and active identity before testing'})
        from wc_radius_settings import configured
        settings = configured('freeradius')
        value['in_use_by'] = (['Enterprise EAP'] if settings.get('eap_enabled') and cert_id in ('ca','server') else []) + (
            ['RadSec'] if (settings.get('radsec_enabled') or settings.get('proxy_use_radsec')) and cert_id in ('ca','radsec') else [])
    except (ValueError, OSError, IndexError):
        value['status'] = 'invalid'
    return value


def listing():
    current = directory()
    users = sorted(p.stem for p in current.glob('user-*.pem') if not p.stem.endswith('-key')) if current else []
    certificates = [inspect(i) for i in (*TYPES, *users)]
    timed = [c for c in certificates if c.get('days_remaining') is not None]
    return {'certificates': certificates, 'clock': wc_time.snapshot(),
            'health':{'statuses':{s:sum(c['status']==s for c in certificates) for s in ('missing','valid','expiring','expired','invalid','time-unverified','not-yet-valid')},
                      'next_expiry':min(timed,key=lambda c:c['days_remaining'])['id'] if timed else None}}


def _write_bytes(path, data, mode=0o600):
    # These files are in an unpublished private staging version.
    path.write_bytes(data)
    path.chmod(mode)


def _permissions(stage):
    import grp
    try:
        gid = grp.getgrnam('freerad').gr_gid
    except KeyError:
        if os.geteuid() == 0:
            raise ValueError('FreeRADIUS service group is unavailable')
        return  # Host fixture runs; target validation verifies the real group.
    for parent in (wc_radius.DATA, root(), root() / 'versions', stage):
        os.chown(parent, -1, gid)
        parent.chmod(0o750)
    for path in stage.iterdir():
        if path.name in ('server-key.pem', 'radsec-key.pem') or path.suffix == '.pem' and not path.name.endswith('-key.pem'):
            os.chown(path, -1, gid)
            path.chmod(0o640)


def _activate(stage):
    _permissions(stage)
    previous = os.readlink(root() / 'live') if (root() / 'live').is_symlink() else None
    temp = root() / ('.live-' + secrets.token_hex(8))
    temp.symlink_to(Path('versions') / stage.name)
    # A power cut soon after a file is made leaves it there and empty: keys that devices already trust.
    os.sync()
    os.replace(temp, root() / 'live')
    os.sync()
    try:
        from wc_radius_settings import configured
        settings = configured('freeradius')
        if settings.get('eap_enabled') or settings.get('radsec_enabled') or settings.get('proxy_enabled') and settings.get('proxy_use_radsec'):
            import subprocess
            subprocess.run(['/usr/sbin/freeradius', '-Cx', '-lstdout'], check=True, capture_output=True, timeout=30)
            if wc_radius.status()['freeradius']['active']:
                subprocess.run(['systemctl', 'restart', 'freeradius.service'], check=True, timeout=25)
    except BaseException:
        (root() / 'live').unlink(missing_ok=True)
        if previous:
            (root() / 'live').symlink_to(previous)
            import subprocess
            if wc_radius.status()['freeradius']['active']:
                subprocess.run(['systemctl', 'restart', 'freeradius.service'], check=True, timeout=25)
        raise
    # As for HTTPS: the active and the previous version; private keys never accumulate forever.
    for path in (root() / 'versions').iterdir():
        if path.name not in (stage.name, Path(previous).name if previous else None):
            shutil.rmtree(path)


@contextmanager
def version():
    versions = root() / 'versions'
    versions.mkdir(mode=0o750, exist_ok=True)
    stage = versions / secrets.token_hex(16)
    current = directory()
    if current:
        shutil.copytree(current, stage, symlinks=False)
    else:
        stage.mkdir(mode=0o750)
    try:
        yield stage
        _activate(stage)
    except BaseException:
        # Never remove a version currently referenced by live.
        if not directory() or directory().resolve() != stage.resolve():
            shutil.rmtree(stage)
        raise


def _params(common_name, days, dns_names):
    from wc_certificates import names_checked
    if not isinstance(common_name, str) or not 1 <= len(common_name) <= 64 or any(ord(c) < 32 for c in common_name):
        raise ValueError('Common name must contain 1–64 printable characters')
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError('Certificate lifetime must be 1–3650 days')
    return names_checked(dns_names) if dns_names else []


def _issue(stage, cert_id, common_name, days, dns_names, algorithm='rsa-2048', organization='WLAN Commander', ip_addresses=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa, ec
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    dns_names = _params(common_name, days, dns_names)
    now = datetime.now(timezone.utc)
    import ipaddress
    if algorithm in ('ecdsa-p256','ecdsa-p384'):
        key = ec.generate_private_key(ec.SECP256R1() if algorithm=='ecdsa-p256' else ec.SECP384R1())
    elif algorithm in ('rsa-2048','rsa-3072','rsa-4096'):
        key = rsa.generate_private_key(public_exponent=65537, key_size=int(algorithm.split('-')[1]))
    else:
        raise ValueError('Unsupported key algorithm')
    if not isinstance(organization,str) or len(organization)>128 or any(ord(c)<32 for c in organization):
        raise ValueError('Invalid organization')
    ips = [ipaddress.ip_address(a) for a in ip_addresses or []]
    if len(ips)>8:
        raise ValueError('Use at most eight IP SANs')
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name),
                         *([x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization)] if organization else [])])
    if cert_id == 'ca':
        issuer, signing_key = subject, key
    else:
        if not (stage / 'ca-key.pem').exists():
            raise ValueError('Generate or import a CA signing identity first')
        ca = _load(stage / 'ca.pem')
        signing_key = serialization.load_pem_private_key((stage / 'ca-key.pem').read_bytes(), password=None)
        issuer = ca.subject
        if ca.not_valid_after_utc <= now + timedelta(days=days):
            raise ValueError('The requested certificate would outlive its CA')
    cert = x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key()).serial_number(
        x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=days))
    is_ca = cert_id == 'ca'
    cert = cert.add_extension(x509.BasicConstraints(ca=is_ca, path_length=0 if is_ca else None), critical=True).add_extension(
        x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=not is_ca and isinstance(key,rsa.RSAPrivateKey),
                      data_encipherment=False, key_agreement=False, key_cert_sign=is_ca, crl_sign=is_ca,
                      encipher_only=False, decipher_only=False), critical=True)
    if not is_ca:
        eku = [ExtendedKeyUsageOID.CLIENT_AUTH] if cert_id == 'client' or cert_id.startswith('user-') else [ExtendedKeyUsageOID.SERVER_AUTH]
        if cert_id == 'radsec':
            eku.append(ExtendedKeyUsageOID.CLIENT_AUTH)
        cert = cert.add_extension(x509.ExtendedKeyUsage(eku), critical=False)
    if dns_names or ips:
        cert = cert.add_extension(x509.SubjectAlternativeName([*[x509.DNSName(n) for n in dns_names],*[x509.IPAddress(ip) for ip in ips]]), critical=False)
    cert = cert.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False).add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), critical=False).sign(signing_key, hashes.SHA256())
    _write_bytes(stage / (cert_id + '.pem'), cert.public_bytes(serialization.Encoding.PEM))
    _write_bytes(stage / (cert_id + '-key.pem'), key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def generate(cert_id, common_name, days=365, dns_names=None, replace=False, algorithm='rsa-2048', organization='WLAN Commander', ip_addresses=None):
    identifier(cert_id)
    with locked(), wc_time.readiness_lease(), version() as stage:
        if (stage / (cert_id + '.pem')).exists() and not replace:
            raise ValueError('Certificate already exists; explicitly select replace')
        if cert_id == 'ca' and any(stage.glob('*.pem')):
            raise ValueError('Use regenerate-all to replace a CA and its dependent identities')
        _issue(stage, cert_id, common_name, days, dns_names or [], algorithm, organization, ip_addresses)
    return inspect(cert_id)


def regenerate_all(common_name='Commander RADIUS Test CA', server_name='radius.test', replace=False):
    with locked(), wc_time.readiness_lease(), version() as stage:
        if list(stage.glob('*.pem')) and not replace:
            raise ValueError('There is a CA already. To make a new one, tick “Replace existing CA”. Devices that trust the old one must then be set up again.')
        for path in stage.glob('*.pem'):
            path.unlink()
        _issue(stage, 'ca', common_name, 3650, [])
        _issue(stage, 'server', server_name, 365, [server_name])
        _issue(stage, 'client', 'Commander test client', 365, [])
        _issue(stage, 'radsec', server_name, 365, [server_name])
    return listing()


def import_identity(cert_id, cert_pem, key_pem=None, replace=False):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    identifier(cert_id)
    if len(cert_pem) > 65536 or key_pem and len(key_pem) > 65536:
        raise ValueError('Certificate import is too large')
    with locked(), wc_time.readiness_lease(), version() as stage:
        if (stage / (cert_id + '.pem')).exists() and not replace:
            raise ValueError('Confirm replacement of the existing identity')
        if cert_id == 'ca' and any(p.stem not in ('ca', 'ca-key') for p in stage.glob('*.pem')):
            raise ValueError('A CA with dependent identities cannot be replaced individually')
        cert = x509.load_pem_x509_certificate(cert_pem.encode())
        if len(x509.load_pem_x509_certificates(cert_pem.encode())) != 1:
            raise ValueError('Import one identity certificate directly signed by the configured CA')
        if not cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
            raise ValueError('The RADIUS identity needs a common name')
        now = datetime.now(timezone.utc)
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
            raise ValueError('The certificate is not currently valid')
        def extension(kind):
            try:
                return cert.extensions.get_extension_for_class(kind).value
            except x509.ExtensionNotFound as error:
                raise ValueError('Certificate is missing a required role extension') from error
        if cert_id == 'ca':
            if not extension(x509.BasicConstraints).ca:
                raise ValueError('A CA certificate is required')
        else:
            ca = _load(stage / 'ca.pem')
            from cryptography.exceptions import InvalidSignature
            try:
                cert.verify_directly_issued_by(ca)
            except (InvalidSignature, TypeError) as error:
                raise ValueError('Identity must be directly signed by the configured CA') from error
            if not ca.not_valid_before_utc <= now < ca.not_valid_after_utc:
                raise ValueError('The configured CA is not currently valid')
            eku = extension(x509.ExtendedKeyUsage)
            required = ExtendedKeyUsageOID.CLIENT_AUTH if cert_id == 'client' or cert_id.startswith('user-') else ExtendedKeyUsageOID.SERVER_AUTH
            if required not in eku or cert_id == 'radsec' and ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
                raise ValueError('Certificate extended key usage does not match its role')
        if key_pem:
            key = serialization.load_pem_private_key(key_pem.encode(), password=None)
            encode = lambda public: public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            if encode(key.public_key()) != encode(cert.public_key()):
                raise ValueError('Certificate and private key do not match')
            _write_bytes(stage / (cert_id + '-key.pem'), key_pem.encode())
        elif cert_id != 'ca':
            raise ValueError('Import the matching private key with a RADIUS identity')
        else:
            (stage / (cert_id + '-key.pem')).unlink(missing_ok=True)
        _write_bytes(stage / (cert_id + '.pem'), cert.public_bytes(serialization.Encoding.PEM))
    return inspect(cert_id)


def delete(cert_id):
    identifier(cert_id)
    from wc_radius_settings import configured
    with locked(), wc_time.readiness_lease():
        settings = configured('freeradius')
        if settings.get('eap_enabled') or settings.get('radsec_enabled') or settings.get('proxy_enabled') and settings.get('proxy_use_radsec'):
            raise ValueError('Disable EAP and RadSec before deleting RADIUS identities')
        with version() as stage:
            if cert_id == 'ca' and any(p.stem not in ('ca', 'ca-key') for p in stage.glob('*.pem')):
                raise ValueError('Remove dependent identities before deleting the CA')
            for suffix in ('.pem', '-key.pem'):
                (stage / (cert_id + suffix)).unlink(missing_ok=True)
    return listing()


def export(cert_id, format='pem', password=None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    identifier(cert_id)
    current = directory()
    if current is None:
        raise ValueError('Certificate is unavailable')
    cert = _load(current / (cert_id + '.pem'))
    if format == 'pem':
        return cert.public_bytes(serialization.Encoding.PEM), cert_id + '.pem', 'application/x-pem-file'
    if format == 'der':
        return cert.public_bytes(serialization.Encoding.DER), cert_id + '.cer', 'application/pkix-cert'
    if format != 'p12' or cert_id == 'ca' or not password or not 8 <= len(password) <= 128:
        raise ValueError('Identity export requires a non-CA identity and an 8–128 character package password')
    with wc_time.readiness_lease():
        key = serialization.load_pem_private_key((current / (cert_id + '-key.pem')).read_bytes(), password=None)
        data = pkcs12.serialize_key_and_certificates(cert_id.encode(), key, cert, [_load(current / 'ca.pem')],
                                                    serialization.BestAvailableEncryption(password.encode()))
    return data, cert_id + '.p12', 'application/x-pkcs12'

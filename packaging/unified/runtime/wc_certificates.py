"""Device-held TLS keys, atomic certificate activation and private-CA ACME."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import wc_identity
import wc_time

ROOT = Path('/data/identity/tls')
WEBROOT = Path('/run/wc-acme')
UNREADABLE = 'The certificate text is not readable. Paste all of it, from BEGIN CERTIFICATE to END CERTIFICATE.'
# The pair the EAP module names that FreeRADIUS is packaged with; the image links Debian's paths to here.
PACKAGED_EAP = Path('/data/settings/radius/packaged-eap')


@contextmanager
def locked():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / 'manage.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _switch(target):
    temporary = ROOT / ('.live-' + secrets.token_hex(8))
    try:
        temporary.symlink_to(target)
        os.replace(temporary, ROOT / 'live')
    finally:
        temporary.unlink(missing_ok=True)


def bootstrap():
    """Preserve legacy identity; one symlink switches the whole key/cert pair."""
    with locked():
        if (ROOT / 'live').is_symlink():
            return
        legacy = ROOT / 'versions' / 'legacy'
        legacy.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ('key.pem', 'cert.pem'):
            wc_identity.atomic(legacy / name, (ROOT / name).read_text())
        _switch(Path('versions/legacy'))


def packaged_eap():
    """This sensor's own certificate for FreeRADIUS until its owner sets up EAP (wc_radius_settings).

    Debian makes the pair while the package is installed, which for an image is once, for every sensor.
    """
    import grp
    if (PACKAGED_EAP / 'key.pem').is_file() and (PACKAGED_EAP / 'cert.pem').is_file():
        return False
    group = grp.getgrnam('freerad').gr_gid
    name = os.uname().nodename.split('.')[0]          # a CN takes 64 characters, a host name 63
    PACKAGED_EAP.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.packaged-eap-', dir=PACKAGED_EAP.parent))
    try:
        with tempfile.TemporaryDirectory() as temporary:
            made = Path(temporary)
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-nodes', '-days', '3650',
                            '-keyout', str(made / 'key.pem'), '-out', str(made / 'cert.pem'), '-subj', '/CN=' + name,
                            '-addext', 'subjectAltName=DNS:' + name + '.local'], check=True, capture_output=True, timeout=60)
            for part, mode in (('key.pem', 0o640), ('cert.pem', 0o644)):
                wc_identity.atomic(stage / part, (made / part).read_text(), mode, gid=group)
        os.chown(stage, -1, group)
        stage.chmod(0o750)
        if PACKAGED_EAP.is_dir():                     # half a pair
            shutil.rmtree(PACKAGED_EAP)
        os.replace(stage, PACKAGED_EAP)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return True


def names_checked(names):
    if not isinstance(names, list) or not 1 <= len(names) <= 8:
        raise ValueError('Provide 1–8 DNS names')
    result = []
    for name in names:
        if not isinstance(name, str) or len(name) > 253 or not all(
                re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                for label in name.split('.')):
            raise ValueError('Use DNS names without wildcards or URL schemes')
        result.append(name.lower())
    return sorted(set(result))


def csr(names):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    names = names_checked(names)
    with locked():
        key_path = ROOT / 'pending.key'
        if not key_path.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            wc_identity.atomic(key_path, key.private_bytes(serialization.Encoding.PEM,
                               serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
        else:
            key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        request = x509.CertificateSigningRequestBuilder().subject_name(
            x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, names[0])])).add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), critical=False).sign(key, hashes.SHA256())
        wc_identity.atomic(ROOT / 'pending.json', json.dumps({'names': names}))
        return {'csr_pem': request.public_bytes(serialization.Encoding.PEM).decode(), 'names': names}


def _trust_checked(ca_pem):
    try:
        ssl.create_default_context(cadata=ca_pem)
    except (ssl.SSLError, ValueError):    # SSLError is an OSError: it read as a sensor that does not answer
        raise ValueError(UNREADABLE) from None


def validate(chain_pem, ca_pem, key_pem, names):
    import wc_time
    wc_time.require_ready()
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID
    try:
        certificates = x509.load_pem_x509_certificates(chain_pem.encode())
    except ValueError:
        raise ValueError(UNREADABLE) from None
    if not certificates:
        raise ValueError('No certificate supplied')
    leaf = certificates[0]
    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    encode = lambda public: public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if encode(key.public_key()) != encode(leaf.public_key()):
        raise ValueError('Certificate does not match this sensor’s CSR key')
    now = datetime.now(timezone.utc)
    if not leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc:
        raise ValueError('Certificate is not currently valid; check device time')
    try:
        actual = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound as error:
        raise ValueError('Certificate requires DNS subject alternative names') from error
    if not set(names).issubset(actual):
        raise ValueError('Certificate does not cover the requested DNS names')
    try:
        if leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError('A CA certificate cannot be used as the device leaf')
    except x509.ExtensionNotFound:
        pass
    try:
        eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.SERVER_AUTH not in eku:
            raise ValueError('Certificate does not permit TLS server authentication')
    except x509.ExtensionNotFound:
        pass
    _trust_checked(ca_pem)
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        for name, value in [('chain.pem', chain_pem), ('ca.pem', ca_pem)]:
            wc_identity.atomic(directory / name, value)
        try:
            subprocess.run(['openssl', 'verify', '-purpose', 'sslserver', '-CAfile', str(directory / 'ca.pem'),
                            '-untrusted', str(directory / 'chain.pem'), str(directory / 'chain.pem')],
                           capture_output=True, check=True, timeout=10)
        except subprocess.CalledProcessError:
            raise ValueError('The CA certificate you gave did not issue this certificate, or a certificate between the two is missing from the chain.') from None


@wc_time.readiness_lease()
def activate(chain_pem, ca_pem, *, reload=True):
    with locked():
        if not (ROOT / 'pending.json').is_file() or not (ROOT / 'pending.key').is_file():
            raise ValueError('Generate a certificate request on this sensor first, and have your CA sign that one.')
        names = json.loads((ROOT / 'pending.json').read_text())['names']
        key_pem = (ROOT / 'pending.key').read_text()
        validate(chain_pem, ca_pem, key_pem, names)
        identifier = secrets.token_hex(16)
        target = Path('versions') / identifier
        destination = ROOT / target
        destination.mkdir(mode=0o700, parents=True)
        for name, value in [('cert.pem', chain_pem), ('key.pem', key_pem), ('ca.pem', ca_pem),
                            ('names.json', json.dumps(names))]:
            wc_identity.atomic(destination / name, value)
        previous = os.readlink(ROOT / 'live')
        _switch(target)
        try:
            if reload:
                subprocess.run(['nginx', '-t'], capture_output=True, check=True, timeout=10)
                subprocess.run(['systemctl', 'reload', 'nginx'], capture_output=True, check=True, timeout=15)
        except BaseException:
            _switch(previous)
            if reload:
                subprocess.run(['systemctl', 'reload', 'nginx'], capture_output=True, timeout=15)
            raise
        # Keep active and previous versions; private keys never accumulate forever.
        for version in (ROOT / 'versions').iterdir():
            if version.is_dir() and not version.is_symlink() and str(version.relative_to(ROOT)) not in {str(target), previous}:
                shutil.rmtree(version)
    import wc_integrations
    wc_integrations.audit('owner', 'certificate.activate', identifier)
    return status()


def status():
    import wc_time
    from cryptography import x509
    path = ROOT / 'live/cert.pem' if (ROOT / 'live').exists() else ROOT / 'cert.pem'
    try:
        leaf = x509.load_pem_x509_certificate(path.read_bytes())
        from cryptography.hazmat.primitives import hashes
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        value = {'names': names, 'fingerprint_sha256': leaf.fingerprint(hashes.SHA256()).hex().upper(),
                 'issuer': leaf.issuer.rfc4514_string(), 'expires': leaf.not_valid_after_utc.timestamp(),
                 'valid_from': leaf.not_valid_before_utc.timestamp(),
                 'self_signed': leaf.issuer == leaf.subject,
                 'expired': datetime.now(timezone.utc) >= leaf.not_valid_after_utc}
    except (OSError, ValueError, x509.ExtensionNotFound):
        value = {'unavailable': True}
    config_path = ROOT / 'acme.json'
    value['acme'] = json.loads(config_path.read_text()) if config_path.exists() else {'enabled': False}
    value['acme'].pop('ca_pem', None)
    outcome = ROOT / 'renewal.json'
    value['renewal'] = json.loads(outcome.read_text()) if outcome.exists() else {'state': 'not_configured'}
    value['clock'] = wc_time.snapshot()
    return value


def configure_acme(enabled, directory_url='', names=None, ca_pem=''):
    if type(enabled) is not bool:
        raise ValueError('Invalid ACME configuration')
    if enabled:
        parsed = urlsplit(directory_url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError('Use an HTTPS ACME directory URL without embedded credentials')
        names = names_checked(names)
        if not ca_pem:
            raise ValueError('Provide the verified CA trust bundle')
        _trust_checked(ca_pem)
    value = {'enabled': enabled, 'directory_url': directory_url, 'names': names or [],
             'ca_sha256': hashlib.sha256(ca_pem.encode()).hexdigest() if enabled else None}
    with locked():
        wc_identity.atomic(ROOT / 'acme.json', json.dumps(value))
        if enabled:
            wc_identity.atomic(ROOT / 'acme-ca.pem', ca_pem)
    import wc_integrations
    wc_integrations.audit('owner', 'certificate.acme.configure')
    return status()


def _outcome(state, **extra):
    """Record the renewal state; identical repeats are not rewritten."""
    path = ROOT / 'renewal.json'
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = {}
    if state in ('current', 'waiting_for_time') and previous.get('state') == state and \
            {k: previous.get(k) for k in extra} == extra:
        return
    wc_identity.atomic(path, json.dumps({'state': state, 'time': time.time(), **extra}))


def renew():
    """Run from the isolated ACME environment, under its service timeout."""
    config_path = ROOT / 'acme.json'
    if not wc_time.snapshot().get('certificate_ready'):
        if config_path.exists() and json.loads(config_path.read_text()).get('enabled'):
            _outcome('waiting_for_time', error='Waiting for current UTC before certificate enrollment or renewal')
        return
    with wc_time.readiness_lease():
        return _renew()


def _renew():
    from acme import client, messages, challenges
    import josepy
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    config_path = ROOT / 'acme.json'
    if not config_path.exists():
        return
    configuration = json.loads(config_path.read_text())
    if not configuration.get('enabled'):
        return
    try:
        current = status()
        lifetime = current.get('expires', 0) - current.get('valid_from', 0)
        renewal_window = min(86400 * 7, max(3600, lifetime / 3))
        active_ca = ROOT / 'live/ca.pem'
        enrolled = (not current.get('self_signed', True) and active_ca.is_file()
                    and hashlib.sha256(active_ca.read_bytes()).hexdigest() == configuration['ca_sha256']
                    and set(configuration['names']).issubset(current.get('names', [])))
    except Exception:
        _outcome('failed', error='Renewal failed; verify device time, DNS, CA trust and HTTP-01 reachability')
        raise
    if enrolled and current.get('expires', 0) - time.time() > renewal_window:
        # Decide before claiming "enrolling": a still-valid certificate is a
        # terminal outcome, so the clock watcher never sees a stale enrollment.
        _outcome('current')
        return
    _outcome('enrolling')
    # Serialize issuance without holding the activation lock across CSR creation.
    with (ROOT / 'renew.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            account_path = ROOT / 'acme-account.key'
            if not account_path.exists():
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                wc_identity.atomic(account_path, key.private_bytes(serialization.Encoding.PEM,
                                   serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
            key = serialization.load_pem_private_key(account_path.read_bytes(), password=None)
            net = client.ClientNetwork(josepy.JWKRSA(key=key), timeout=15)
            net.verify_ssl = str(ROOT / 'acme-ca.pem')
            account = ROOT / 'acme-account.json'
            # Reuse accounts only for the exact configured issuer.
            if account.exists():
                saved = json.loads(account.read_text())
                if saved['directory_url'] == configuration['directory_url']:
                    net.account = messages.RegistrationResource.from_json(saved['registration'])
            directory = client.ClientV2.get_directory(configuration['directory_url'], net)
            authority = client.ClientV2(directory, net)
            if net.account is None:
                registration = authority.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
                wc_identity.atomic(account, json.dumps({'directory_url': configuration['directory_url'],
                                                       'registration': registration.to_json()}))
            request = csr(configuration['names'])
            order = authority.new_order(request['csr_pem'].encode())
            created = []
            try:
                WEBROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
                WEBROOT.chmod(0o755)  # UMask=0077 must not hide public challenges from Nginx.
                for authorization in order.authorizations:
                    challenge = next((item for item in authorization.body.challenges if isinstance(item.chall, challenges.HTTP01)), None)
                    if challenge is None:
                        raise ValueError('The configured CA does not offer HTTP-01')
                    response, validation = challenge.response_and_validation(net.key)
                    name = challenge.chall.encode('token')
                    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', name):
                        raise ValueError('Invalid ACME challenge token')
                    path = WEBROOT / name
                    wc_identity.atomic(path, validation, mode=0o644)
                    created.append(path)
                    authority.answer_challenge(challenge, response)
                finished = authority.poll_and_finalize(order, deadline=datetime.now() + timedelta(seconds=90))
                # An operator disabling or changing the issuer mid-order wins.
                if json.loads(config_path.read_text()) != configuration:
                    raise ValueError('ACME configuration changed during issuance')
                activate(finished.fullchain_pem, (ROOT / 'acme-ca.pem').read_text())
                wc_identity.atomic(ROOT / 'renewal.json', json.dumps({'state': 'renewed', 'time': time.time()}))
            finally:
                for path in created:
                    path.unlink(missing_ok=True)
        except Exception:
            wc_identity.atomic(ROOT / 'renewal.json', json.dumps({'state': 'failed', 'time': time.time(),
                                     'error': 'Renewal failed; verify device time, DNS, CA trust and HTTP-01 reachability'}))
            raise


if __name__ == '__main__':
    import sys
    packaged_eap() if sys.argv[1:] == ['packaged-eap'] else renew()

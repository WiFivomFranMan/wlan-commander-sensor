"""Owner-managed, opt-in sensor access. Daemon keys never leave private DATA.

Tailscale is an owner-controlled component (Architecture-Documentation/unified/tailscale-component.md):
- settings.json holds the owner's settings at full fidelity, including a control
  server of their own (Headscale); connect builds `tailscale up` from them, and
  the defaults are exactly the sensor-only options this console always used;
- "managed by me" stops the console changing anything; status stays read-only;
- the version policy decides whether an image update keeps the owner's version
  (wc_userlayer reads it), and `upgrade` changes the version with a health check
  that reinstalls the previous package when it fails.
"""
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import urlsplit

from wc_identity import atomic
import wc_integrations
import wc_resources
import wc_runtime

ROOT = Path('/data/settings/tailscale')
LEGACY = Path('/var/lib/tailscale')
CLI = '/usr/bin/tailscale'
DAEMON = '/usr/sbin/tailscaled'
UNIT = 'tailscaled.service'
HELPER = '/usr/local/sbin/wc-tailscale'
PACKAGE = 'tailscale'
# What was pinned into this image.
IMAGE_RECEIPT = Path('/usr/share/doc/wc-tailscale/build.json')
# APT's archive directory on DATA (package_storage_runtime): wc_userlayer
# hard-links carried packages from here, so a download is never stored twice.
PACKAGE_CACHE = Path('/data/package-cache/archives')
UPGRADE_UNIT = 'wc-tailscale-upgrade'
UPGRADE_RUNNING = ('starting', 'preparing', 'downloading', 'installing', 'checking', 'reverting')
HEALTH_WAIT = 60

DEFAULT_CONTROL = 'https://controlplane.tailscale.com'
# Tailscale's own names for its control server; either one is the default.
VENDOR_CONTROL = ('controlplane.tailscale.com', 'login.tailscale.com')
EXIT_ROUTES = ('0.0.0.0/0', '::/0')
SETTINGS_SCHEMA = 1
DEFAULTS = dict(control_url=DEFAULT_CONTROL, hostname='', accept_routes=False, advertise_routes=[],
                advertise_exit_node=False, exit_node='', exit_node_allow_lan_access=True, ssh=False,
                accept_dns=False, advertise_tags=[], managed_by_owner=False, version_policy='image')
# The settings `tailscale up` applies; the other two are Commander's own.
UP_FIELDS = tuple(k for k in DEFAULTS if k not in ('managed_by_owner', 'version_policy'))
# Daemon preferences with no setting here. Commander's connect resets them, so
# an enrollment using one is never imported: the owner keeps managing it.
UNMANAGED_PREFS = (('ShieldsUp', True, 'shields-up'), ('NoSNAT', True, 'snat-subnet-routes=false'),
                   ('RunWebClient', True, 'webclient'), ('PostureChecking', True, 'posture-checking'))
HOSTNAME = re.compile(r'[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?')
NODE_NAME = re.compile(r'[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?')
TAG = re.compile(r'tag:[A-Za-z][A-Za-z0-9-]{0,62}')
VERSION = re.compile(r'[0-9][A-Za-z0-9.+~-]{0,62}')
DNS_HOST = re.compile(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*')


class Refusal(ValueError):
    """A reason written for the owner: never CLI output, never a secret."""


def run(*args, timeout=10, cwd=None, env=None):
    try:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, cwd=cwd,
                              env=None if env is None else {**os.environ, **env})
    except (OSError, subprocess.TimeoutExpired) as error:
        # CLI output can contain authorization URLs and account information.
        raise ValueError('Tailscale did not respond. Check its service and Internet connection.') from error


def checked(*args):
    value = run(*args)
    if value.returncode:
        raise ValueError('Tailscale could not complete the request. Check its service and Internet connection.')
    return value


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Tailscale state must be a private, owner-controlled directory')


def legacy_state():
    return (LEGACY / 'tailscaled.state').is_file() and not (ROOT / 'state/tailscaled.state').exists()


# --------------------------------------------------------------------------
# owner settings (settings.json, schema 1); the auth key is a separate 0600 file
# --------------------------------------------------------------------------

def auth_key_path():
    return ROOT / 'auth-key'


def control_host(url):
    try:
        parts = urlsplit(url)
        return parts.hostname, parts.port
    except (ValueError, TypeError, AttributeError):
        return None, None


def canonical_control(value):
    """The control server as https://host[:port][/path], or None if it is not one."""
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        return None
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if (parts.scheme != 'https' or not host or parts.username or parts.password or parts.query
            or parts.fragment or not re.fullmatch(r'[A-Za-z0-9._~/%-]*', parts.path)):
        return None
    try:
        address = ipaddress.ip_address(host)
        host = f'[{address}]' if address.version == 6 else str(address)
    except ValueError:
        if not DNS_HOST.fullmatch(host) or len(host) > 253:
            return None
    if host in VENDOR_CONTROL and port in (None, 443) and parts.path.strip('/') == '':
        return DEFAULT_CONTROL
    return 'https://' + host + (f':{port}' if port not in (None, 443) else '') + parts.path.rstrip('/')


def vendor_control(url):
    return canonical_control(url) == DEFAULT_CONTROL


def same_control(a, b):
    first, second = canonical_control(a) or a, canonical_control(b) or b
    return first == second


def validate(value):
    """A complete, normalised settings dict, or Refusal naming the first problem."""
    if not isinstance(value, dict):
        raise Refusal('Tailscale settings must be an object')
    unknown = sorted(set(value) - set(DEFAULTS))
    if unknown:
        name = unknown[0] if re.fullmatch(r'[a-z_]{1,40}', str(unknown[0])) else 'that name'
        raise Refusal(f'There is no Tailscale setting called {name}')
    result = {**json.loads(json.dumps(DEFAULTS)), **value}
    for name in ('accept_routes', 'advertise_exit_node', 'exit_node_allow_lan_access', 'ssh', 'accept_dns',
                 'managed_by_owner'):
        if not isinstance(result[name], bool):
            raise Refusal(f'{name} must be true or false')
    control = canonical_control(result['control_url'])
    if control is None:
        raise Refusal('The control server must be an https:// address, such as https://headscale.example.com')
    result['control_url'] = control
    if not isinstance(result['hostname'], str) or (result['hostname'] and not HOSTNAME.fullmatch(result['hostname'])):
        raise Refusal('The Tailscale name must be letters, digits and dashes, at most 63 characters')
    routes = result['advertise_routes']
    if not isinstance(routes, list) or len(routes) > 64:
        raise Refusal('Advertised routes must be a list of at most 64 subnets')
    networks = []
    for route in routes:
        try:
            network = ipaddress.ip_network(route.strip() if isinstance(route, str) else None, strict=True)
        except (ValueError, TypeError):
            raise Refusal(f'{str(route)[:64]!r} is not a subnet such as 192.168.1.0/24 (no host bits set)') from None
        if network.prefixlen == 0:
            raise Refusal('To route all traffic, offer this sensor as an exit node instead of advertising '
                          + str(network))
        networks.append(network)
    result['advertise_routes'] = [str(n) for n in sorted(set(networks), key=lambda n: (n.version, n))]
    exit_node = result['exit_node']
    if not isinstance(exit_node, str) or len(exit_node) > 253:
        raise Refusal('The exit node must be its Tailscale IP address or name')
    exit_node = exit_node.strip()
    if exit_node:
        try:
            exit_node = str(ipaddress.ip_address(exit_node))
        except ValueError:
            if not NODE_NAME.fullmatch(exit_node):
                raise Refusal('The exit node must be its Tailscale IP address or name') from None
    result['exit_node'] = exit_node
    if exit_node and result['advertise_exit_node']:
        raise Refusal('This sensor cannot use an exit node and offer itself as one at the same time')
    tags = result['advertise_tags']
    if not isinstance(tags, list) or len(tags) > 32 or not all(isinstance(t, str) and TAG.fullmatch(t) for t in tags):
        raise Refusal('Tags must look like tag:sensors (a letter first, then letters, digits or dashes)')
    result['advertise_tags'] = sorted(set(tags))
    policy = result['version_policy']
    if not (isinstance(policy, str) and (policy in ('image', 'vendor-latest')
                                         or (policy.startswith('pinned:') and VERSION.fullmatch(policy[7:])))):
        raise Refusal('The version policy must be image, vendor-latest or pinned:<version>')
    return result


def read_settings():
    """(settings, problem). Never raises: a damaged file reads as the defaults plus a problem."""
    try:
        raw = json.loads((ROOT / 'settings.json').read_text())
    except FileNotFoundError:
        return validate({}), None
    except (OSError, ValueError):
        return validate({}), 'The saved Tailscale settings could not be read; the defaults are shown'
    if not isinstance(raw, dict) or raw.get('schema') != SETTINGS_SCHEMA:
        return validate({}), 'The saved Tailscale settings are from another version; the defaults are shown'
    try:
        return validate({k: v for k, v in raw.items() if k != 'schema'}), None
    except Refusal as error:
        return validate({}), 'The saved Tailscale settings are invalid (' + str(error) + '); the defaults are shown'


def load_settings():
    settings, problem = read_settings()
    if problem:
        raise Refusal(problem.split(';')[0] + '. Save the settings again before changing Tailscale.')
    return settings


def write_settings(settings):
    atomic(ROOT / 'settings.json', json.dumps(dict(schema=SETTINGS_SCHEMA, **validate(settings)), indent=1,
                                               sort_keys=True) + '\n')


def public(settings):
    """What any status shows: the settings without the auth key, and whether one is set."""
    return dict(settings, auth_key_set=auth_key_path().is_file())


def valid_auth_key(value):
    # Never echo the value back, not even in part.
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not re.fullmatch(r'[\x21-\x7e]+', value):
        raise Refusal('The auth key must be the key text only: printable characters, no spaces')
    return value


def configure(changes, auth_key=None, clear_auth_key=False):
    """Save the owner's settings. Applying them is connect's job; nothing here touches the daemon."""
    if not isinstance(changes, dict):
        raise Refusal('Tailscale settings must be an object')
    with settings_lock():
        current, _ = read_settings()
        merged = validate({**current, **changes})
        policy = merged['version_policy']
        if policy.startswith('pinned:') and policy != current['version_policy']:
            installed, _ = installed_package()
            if policy[7:] != installed:
                raise Refusal(f'Tailscale {installed or "(none)"} is installed. Pin that version, or use Upgrade '
                              f'to install {policy[7:]} first')
        if auth_key is not None and clear_auth_key:
            raise Refusal('Set a new auth key or clear it, not both')
        if auth_key is not None:
            atomic(auth_key_path(), valid_auth_key(auth_key))
        elif clear_auth_key:
            auth_key_path().unlink(missing_ok=True)
        write_settings(merged)
    wc_integrations.audit('owner', 'tailscale.settings', 'auth key ' + (
        'set' if auth_key is not None else 'cleared' if clear_auth_key else 'unchanged'))
    return status(include_login=True)


@contextmanager
def settings_lock():
    if os.geteuid() != 0 or not os.path.ismount('/data'):
        raise ValueError('Mounted persistent DATA and administrator privileges are required')
    private_directory(ROOT)
    with (ROOT / 'control.lock').open('a') as lock:
        try_lock(lock)
        yield


def try_lock(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refusal('Another Tailscale change is in progress; try again when it finishes') from None


# --------------------------------------------------------------------------
# what `tailscale up` is given
# --------------------------------------------------------------------------

def up_flags(settings):
    """The owner's settings as flags. The first six are the console's original, fixed set."""
    flag = lambda value: 'true' if value else 'false'
    flags = ['--accept-dns=' + flag(settings['accept_dns']), '--accept-routes=' + flag(settings['accept_routes']),
             '--ssh=' + flag(settings['ssh']), '--advertise-routes=' + ','.join(settings['advertise_routes']),
             '--advertise-exit-node=' + flag(settings['advertise_exit_node']), '--exit-node=' + settings['exit_node']]
    if settings['exit_node']:
        flags.append('--exit-node-allow-lan-access=' + flag(settings['exit_node_allow_lan_access']))
    if settings['hostname']:
        flags.append('--hostname=' + settings['hostname'])
    if settings['advertise_tags']:
        flags.append('--advertise-tags=' + ','.join(settings['advertise_tags']))
    if not vendor_control(settings['control_url']):
        flags.append('--login-server=' + settings['control_url'])
    return flags


def up_arguments(settings, applied=None, live_control=None, enrolled=False):
    """`tailscale up` for these settings.

    Unchanged defaults give exactly the console's original command. Once either
    the settings or what was last applied differ from the defaults, --reset is
    added: `up` otherwise refuses to drop a non-default setting it is not given
    ("requires mentioning all non-default flags"), so clearing a hostname or a
    route would fail. Moving an enrolled node to another control server needs
    --force-reauth, which is a new sign-in there.
    """
    defaults = up_flags(validate({}))
    flags = up_flags(settings)
    arguments = [CLI, 'up', '--json', '--timeout=5s']
    if flags != defaults or (applied is not None and up_flags(applied) != defaults):
        arguments.append('--reset')
    if live_control and enrolled and not same_control(live_control, settings['control_url']):
        arguments.append('--force-reauth')
    arguments += flags
    if auth_key_path().is_file():
        # The CLI reads the key from the file, so it is never on a command line.
        arguments.append('--auth-key=file:' + str(auth_key_path()))
    return arguments


def read_applied():
    try:
        value = json.loads((ROOT / 'applied.json').read_text())
        return validate({k: value['settings'][k] for k in UP_FIELDS})
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_applied(settings):
    atomic(ROOT / 'applied.json', json.dumps(dict(schema=1, settings={k: settings[k] for k in UP_FIELDS}),
                                             indent=1, sort_keys=True) + '\n')


# --------------------------------------------------------------------------
# reading the daemon, defensively: unknown fields are ignored, and anything
# that does not parse is "unavailable", never a guess
# --------------------------------------------------------------------------

STATES = {'Running': 'connected', 'NeedsLogin': 'needs_login', 'NeedsMachineAuth': 'needs_approval',
          'Stopped': 'disconnected', 'Starting': 'connecting'}


def backend(raw, login_hosts=()):
    """The status fields Commander shows, from `tailscale status --json`, or None."""
    if not isinstance(raw, dict):
        return None
    state = raw.get('BackendState')
    own = raw.get('Self') or {}
    addresses = raw.get('TailscaleIPs') or []
    if not isinstance(state, str) or not isinstance(own, dict) or not isinstance(addresses, list):
        return None
    value = dict(state=STATES.get(state, 'unavailable'), addresses=[], dns_name=None)
    if state == 'Running' and own.get('Online') is False:
        value['state'] = 'connecting'
    for address in addresses[:8]:
        try:
            value['addresses'].append(str(ipaddress.ip_address(address)))
        except (ValueError, TypeError):
            continue
    name = own.get('DNSName')
    if isinstance(name, str) and len(name) <= 253:
        value['dns_name'] = name.rstrip('.')
    url = login_url(raw.get('AuthURL'), login_hosts)
    if url:
        value['login_url'] = url
    return value


def read_json(*args):
    try:
        result = run(*args)
        if result.returncode:
            return None
        return json.loads(result.stdout)
    except ValueError:
        return None


def read_prefs():
    """`tailscale debug prefs` (present in every pinned version), or None. Never logged."""
    raw = read_json(CLI, 'debug', 'prefs')
    return raw if isinstance(raw, dict) else None


def prefs_view(raw):
    """The daemon's preferences in settings form, or None if they do not parse."""
    if not isinstance(raw, dict):
        return None
    try:
        control = raw.get('ControlURL') or DEFAULT_CONTROL
        routes = [str(ipaddress.ip_network(r)) for r in raw.get('AdvertiseRoutes') or []]
        tags = raw.get('AdvertiseTags') or []
        strings = [control, raw.get('Hostname') or '', raw.get('ExitNodeIP') or '', raw.get('ExitNodeID') or '', *tags]
        if not all(isinstance(s, str) for s in strings) or not isinstance(tags, list):
            return None
        return dict(control_url=canonical_control(control) or control, hostname=raw.get('Hostname') or '',
                    accept_routes=raw.get('RouteAll') is True, accept_dns=raw.get('CorpDNS') is True,
                    ssh=raw.get('RunSSH') is True,
                    advertise_routes=sorted((r for r in set(routes) if r not in EXIT_ROUTES),
                                            key=lambda r: (ipaddress.ip_network(r).version, ipaddress.ip_network(r))),
                    advertise_exit_node=all(r in routes for r in EXIT_ROUTES),
                    exit_node=raw.get('ExitNodeIP') or '', exit_node_id=raw.get('ExitNodeID') or '',
                    exit_node_allow_lan_access=raw.get('ExitNodeAllowLANAccess') is True, advertise_tags=sorted(tags))
    except (ValueError, TypeError, AttributeError):
        return None


def differences(view, settings):
    """UP_FIELDS on which the daemon's preferences differ from these settings."""
    names = []
    for name in UP_FIELDS:
        wanted, actual = settings[name], view[name]
        if name == 'control_url':
            same = same_control(actual, wanted)
        elif name == 'exit_node':
            # A node named rather than addressed is held by the daemon as an ID.
            same = (actual == wanted or bool(wanted and view['exit_node_id'] and not actual)) if wanted else \
                not (actual or view['exit_node_id'])
        elif name == 'exit_node_allow_lan_access':
            same = not settings['exit_node'] or actual == wanted
        else:
            same = actual == wanted
        if not same:
            names.append(name)
    return names


def login_url(value, hosts=()):
    """Only an https sign-in page of Tailscale's or of the control server in use."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    allowed = {('login.tailscale.com', None)} | {(h, p) for h, p in hosts if h}
    if (parts.scheme == 'https' and not parts.username and not parts.password
            and any(parts.hostname == h and port in ((None, 443) if p in (None, 443) else (p,)) for h, p in allowed)):
        return value
    return None


def observe(settings):
    """(backend fields or None, preference view or None) from the running daemon."""
    view = prefs_view(read_prefs())
    hosts = [control_host(settings['control_url'])] + ([control_host(view['control_url'])] if view else [])
    return backend(read_json(CLI, 'status', '--json', '--peers=false'), hosts), view


def adoption(view, observed, settings):
    """Why the console must ask before it may change this enrollment, or None."""
    if settings['managed_by_owner']:
        return None
    if legacy_state():
        return dict(reason='legacy_state')
    if view is None or observed is None or observed['state'] == 'needs_login':
        return None
    reference = read_applied() or validate({})
    changed = differences(view, reference)
    if changed:
        return dict(reason='foreign_prefs', control_url=view['control_url'], differences=changed)
    return None


def installed_package():
    """(version, held) of the installed tailscale package, or (None, False)."""
    try:
        result = run('dpkg-query', '--show', '--showformat=${Version}\t${db:Status-Want}\t${db:Status-Status}', PACKAGE)
    except ValueError:
        return None, False
    fields = result.stdout.strip().split('\t')
    if result.returncode or len(fields) != 3 or fields[2] != 'installed':
        return None, False
    return fields[0], fields[1] == 'hold'


def image_version():
    try:
        value = json.loads(IMAGE_RECEIPT.read_text()).get('version')
        return value if isinstance(value, str) and VERSION.fullmatch(value) else None
    except (OSError, ValueError, AttributeError):
        return None


def upgrade_status():
    for path in (wc_runtime.path('wc-tailscale', 'upgrade.json'), ROOT / 'upgrade.json'):
        try:
            value = json.loads(path.read_text())
            if isinstance(value, dict):
                return value
        except (OSError, ValueError):
            continue
    return None


# Backend states of a node that has a login: what Sign out acts on. A sign-in
# link that was never used (needs_login) is not one; a login waiting for the
# tailnet administrator's approval (needs_approval) is.
SIGNED_IN = ('connected', 'connecting', 'needs_approval', 'disconnected')


def login_recorded(path):
    """Whether a stopped daemon's state file holds a login, read without starting it.

    tailscaled.state is a JSON object of base64 values (seen with
    Tailscale 1.104.1): a login adds `_current-profile`, its entry in
    `_profiles` with a node ID, and that profile's preferences with a node key;
    `tailscale logout` empties `_profiles` and deletes the preferences; a sign-in
    that was never completed leaves only `_machinekey`. The node key is decoded
    in memory to test for its presence and never returned. A file this does not
    recognise reads as a login, so Sign out stays available rather than hidden.
    """
    import base64
    import binascii
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    if not isinstance(raw, dict):
        return True
    if '_current-profile' not in raw:
        return False                                  # never signed in, or a sign-in never completed
    try:
        current = base64.b64decode(raw['_current-profile'], validate=True).decode()
        profiles = json.loads(base64.b64decode(raw['_profiles'], validate=True))
        if not isinstance(profiles, dict):
            return True
        profile = next((p for p in profiles.values() if isinstance(p, dict) and p.get('Key') == current), None)
        if profile is None or current not in raw:
            return False                              # signed out
        prefs = json.loads(base64.b64decode(raw[current], validate=True))
        config = prefs.get('Config') or {}
        return bool(profile.get('NodeID')) and prefs.get('LoggedOut') is not True and bool(config.get('PrivateNodeKey'))
    except (KeyError, ValueError, TypeError, AttributeError, binascii.Error, UnicodeDecodeError):
        return True


def status(include_login=False):
    available = Path(CLI).is_file() and Path(DAEMON).is_file()
    settings, problem = read_settings()
    installed, held = installed_package() if available else (None, False)
    policy = settings['version_policy']
    value = dict(schema=1, available=available, enabled=(ROOT / 'enabled').is_file(),
                 state='disabled', addresses=[], dns_name=None, adoption_required=legacy_state(),
                 enrolled=False, managed_by_owner=settings['managed_by_owner'],
                 control_url=None, settings_applied=None, adoption=None, settings=public(settings),
                 settings_error=problem,
                 version=dict(policy=policy, installed=installed, held=held, image=image_version(),
                              pinned=policy[7:] if policy.startswith('pinned:') else None),
                 upgrade=upgrade_status())
    if not available:
        value['state'] = 'unsupported'
        value['enrolled'] = login_recorded(ROOT / 'state/tailscaled.state')
        return value
    observed, view = observe(settings)
    # The daemon answers for itself when it can; stopped, or in a state this
    # console does not know, its state file does. Never started just to ask.
    value['enrolled'] = observed['state'] in SIGNED_IN if observed and observed['state'] != 'unavailable' \
        else login_recorded(ROOT / 'state/tailscaled.state')
    if observed is None:
        # Managed by the owner, this reads "managed by you, status unavailable".
        value['state'] = 'unavailable' if value['enabled'] or settings['managed_by_owner'] else 'disabled'
    else:
        if not include_login:
            observed.pop('login_url', None)
        value.update(observed)
    if view is not None:
        value['control_url'] = view['control_url']
        value['settings_applied'] = not differences(view, settings)
    value['adoption'] = adoption(view, observed, settings)
    return value


# --------------------------------------------------------------------------
# changing Tailscale: connect, disconnect, sign out, adopt
# --------------------------------------------------------------------------

@contextmanager
def exclusive():
    if os.geteuid() != 0 or not os.path.ismount('/data'):
        raise ValueError('Mounted persistent DATA and administrator privileges are required')
    private_directory(ROOT)
    with (ROOT / 'control.lock').open('a') as lock:
        try_lock(lock)
        try:
            lease = wc_resources.call(dict(op='acquire', resources=['maintenance'], owner='Tailscale settings'))
        except wc_resources.BusyError as error:
            raise Refusal(str(error)) from None          # "Busy: <job>; stop that job first"
        try:
            with wc_resources.attached(lease['token']):
                yield
        except wc_resources.ReleaseError as error:
            raise Refusal('The Tailscale change was made, but its maintenance reservation could not be '
                          'given back: ' + str(error)) from None


def copy_legacy():
    """Copy manual enrollment only after explicit owner action; retain its original."""
    if not legacy_state():
        raise ValueError('No manual Tailscale enrollment needs adoption')
    checked('systemctl', 'stop', UNIT)
    destination = ROOT / 'state'
    if destination.exists():
        raise ValueError('Tailscale state already exists; preserve and inspect both enrollments')
    staged = ROOT / 'adoption-in-progress'
    if staged.exists():
        raise ValueError('An incomplete adoption needs inspection; original enrollment is preserved')
    # Do not follow filesystem links or import sockets/device files.
    for entry in [LEGACY, *LEGACY.rglob('*')]:
        import stat
        info = entry.lstat()
        if entry.is_symlink() or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError('Manual Tailscale state contains an unsupported file type')
    def copy(source, destination):
        import hashlib
        shutil.copy2(source, destination)
        def digest(path):
            with Path(path).open('rb') as stream:
                return hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest(source) != digest(destination):
            raise ValueError('Manual enrollment copy failed verification; original state is preserved')
        return destination
    shutil.copytree(LEGACY, staged, copy_function=copy)
    for entry in [staged, *staged.rglob('*')]:
        entry.chmod(0o700 if entry.is_dir() else 0o600)
        if entry.is_file():
            with entry.open('rb') as stream:
                os.fsync(stream.fileno())
    os.sync()
    os.replace(staged, destination)
    atomic(ROOT / 'adopted', '1\n')


def importable(raw, current):
    """The settings that reproduce this enrollment, or Refusal saying why they cannot."""
    view = prefs_view(raw)
    if view is None:
        raise Refusal('The console could not read this enrollment\'s settings. Choose "Keep managing it yourself".')
    unmanaged = [flag for key, value, flag in UNMANAGED_PREFS if raw.get(key) == value]
    if raw.get('OperatorUser'):
        unmanaged.append('operator')
    if raw.get('AdvertiseServices'):
        unmanaged.append('advertise services')
    if isinstance(raw.get('AppConnector'), dict) and raw['AppConnector'].get('Advertise'):
        unmanaged.append('advertise-connector')
    if raw.get('NetfilterMode') not in (None, 2):
        unmanaged.append('netfilter-mode')
    if unmanaged:
        raise Refusal('This enrollment uses Tailscale options the console does not manage ('
                      + ', '.join(unmanaged) + '). Choose "Keep managing it yourself", or remove them first.')
    if view['exit_node_id'] and not view['exit_node']:
        raise Refusal('This enrollment names its exit node in a form the console cannot read back. '
                      'Choose "Keep managing it yourself", or set the exit node by IP address first.')
    try:
        return validate({**current, **{k: view[k] for k in UP_FIELDS}, 'managed_by_owner': False})
    except Refusal as error:
        raise Refusal('This enrollment cannot be described by the console\'s settings: ' + str(error)
                      + '. Choose "Keep managing it yourself".') from None


def adopt(mode):
    """The owner's answer for an enrollment the console did not make.

    manage_myself: managed mode on; the enrollment, unit and daemon are untouched.
    commander: a legacy enrollment is copied to DATA first; the daemon's current
    preferences become the settings, so the next connect changes nothing.
    """
    current, _ = read_settings()
    if mode == 'manage_myself':
        write_settings(dict(current, managed_by_owner=True))
        return
    if mode != 'commander':
        raise Refusal('Choose to keep managing Tailscale yourself, or to let Commander manage it')
    legacy = legacy_state()
    if legacy:
        copy_legacy()
        atomic(ROOT / 'enabled', '1\n')
        checked('systemctl', 'start', UNIT)
    raw = None
    for _ in range(10 if legacy else 1):
        raw = read_prefs()
        if raw is not None:
            break
        time.sleep(1)
    try:
        imported = importable(raw, current)
    except Refusal:
        if legacy:
            # The copy stays on DATA; the daemon goes back to how the owner left it.
            run('systemctl', 'stop', UNIT)
            (ROOT / 'enabled').unlink(missing_ok=True)
        raise
    write_settings(imported)
    write_applied(imported)


def refuse_if_managed():
    settings, _ = read_settings()
    if settings['managed_by_owner']:
        raise Refusal('Tailscale is managed by you, so the console does not change it. '
                      'Turn off "Managed by me" in the Tailscale settings first.')


def connect():
    if legacy_state():
        raise Refusal('Adopt the existing manual enrollment before connecting')
    settings = load_settings()
    observed, view = observe(settings)
    if adoption(view, observed, settings) is None:
        private_directory(ROOT / 'state')
        atomic(ROOT / 'enabled', '1\n')
        checked('systemctl', 'enable', '--now', UNIT)
        observed, view = observe(settings)
    for _ in range(5):
        # A daemon that has only just started answers within a few seconds; an
        # enrollment it holds must be seen before anything is applied over it.
        if observed is not None:
            break
        time.sleep(1)
        observed, view = observe(settings)
    found = adoption(view, observed, settings)
    if found:
        raise Refusal(f'This sensor\'s Tailscale was set up outside the console (control server '
                      f'{view["control_url"]}). Choose "Keep managing it yourself" or "Let Commander manage it" first.')
    enrolled = observed is not None and observed['state'] in SIGNED_IN
    reply = run(*up_arguments(settings, read_applied(), view and view['control_url'], enrolled), timeout=20)
    after = prefs_view(read_prefs())
    if (after is not None and not differences(after, settings)) or (after is None and reply.returncode == 0):
        write_applied(settings)
    observed = status(include_login=True)
    if reply.returncode and not observed.get('login_url') and observed['state'] not in ('needs_login', 'needs_approval'):
        raise Refusal('Tailscale could not connect. Check Internet access, the control server address and the '
                      'service status.')


def control(action, mode=None):
    if action not in ('connect', 'disconnect', 'logout', 'adopt'):
        raise ValueError('Choose connect, disconnect, sign out or adopt')
    if not Path(CLI).is_file() or not Path(DAEMON).is_file():
        raise ValueError('This image does not include Tailscale')
    with exclusive():
        refuse_if_managed()
        if action == 'adopt':
            adopt(mode)
        else:
            if action == 'connect':
                connect()
            else:
                # A disabled daemon is already disconnected. Logout must contact the
                # daemon, so start it using the retained enrollment first.
                if action == 'logout' or (ROOT / 'enabled').exists():
                    atomic(ROOT / 'enabled', '1\n')
                    checked('systemctl', 'start', UNIT)
                    checked(CLI, 'logout' if action == 'logout' else 'down')
                (ROOT / 'enabled').unlink(missing_ok=True)
                checked('systemctl', 'disable', '--now', UNIT)
        wc_integrations.audit('owner', 'tailscale.' + action, mode or '')
        return status(include_login=True)


# --------------------------------------------------------------------------
# health: the same control server, still enrolled (upgrades and image updates)
# --------------------------------------------------------------------------

def snapshot():
    version, _ = installed_package()
    active = run('systemctl', 'is-active', '--quiet', UNIT).returncode == 0
    observed, view = observe(read_settings()[0]) if active else (None, None)
    return dict(version=version, active=active, state=observed['state'] if observed else None,
                control_url=view['control_url'] if view else None)


def problem(before, now):
    """Why `now` is not the Tailscale of `before`, or None."""
    if not now['active']:
        return 'the Tailscale service is not running'
    if now['state'] is None or now['control_url'] is None:
        return 'the Tailscale service does not answer'
    if before['control_url'] and not same_control(before['control_url'], now['control_url']):
        return f'it uses control server {now["control_url"]}, not {before["control_url"]}'
    if before['state'] == 'connected' and now['state'] != 'connected':
        return f'it is not connected ({now["state"]})'
    if before['state'] in SIGNED_IN and now['state'] not in SIGNED_IN:
        return 'it is no longer signed in' if now['state'] == 'needs_login' else f'it is not signed in ({now["state"]})'
    return None


def wait_healthy(before, wait, interval=2):
    deadline = time.monotonic() + wait
    while True:
        now = snapshot()
        reason = problem(before, now)
        if reason is None or time.monotonic() >= deadline:
            return reason, now
        time.sleep(interval)


def baseline():
    """For wc-update stage: what to expect after an image update. Never changes anything."""
    now = snapshot()
    # Signed in, as status means it, and running, so confirm has something to compare.
    enrolled = bool(now['active'] and now['control_url'] and now['state'] in SIGNED_IN)
    return dict(schema=1, enrolled=enrolled, control_url=now['control_url'], state=now['state'])


def health(control_url, wait=90):
    """For wc-update confirm: [(check, ok, detail)], only asked when enrolled before the update."""
    reason, now = wait_healthy(dict(active=True, state='disconnected', control_url=control_url), wait)
    return [('still enrolled', reason is None,
             reason or f'{now["state"]} on {now["control_url"]}')]


# --------------------------------------------------------------------------
# component upgrade: download, keep the current .deb, install, check, revert
# --------------------------------------------------------------------------

def progress_path():
    return wc_runtime.path('wc-tailscale', 'upgrade.json')


def report(**value):
    wc_runtime.live_write(progress_path(), json.dumps(dict(value, time=time.time())) + '\n')


def deb_name(version, architecture):
    return f'{PACKAGE}_{version.replace(":", "%3a")}_{architecture}.deb'


def valid_version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise Refusal('A Tailscale version looks like 1.104.1')
    return value


def upgrade(to=None):
    """Validate now; the work runs as a transient unit, so a phone disconnecting cannot stop it halfway."""
    if to is not None:
        valid_version(to)
    settings = load_settings()
    policy = settings['version_policy']
    if policy == 'image':
        raise Refusal('Tailscale follows the image version, so an upgrade would be replaced by the next image '
                      'update. Choose "Latest from Tailscale" or "Pinned" first.')
    if policy.startswith('pinned:') and to is None:
        raise Refusal(f'Tailscale is pinned to {policy[7:]}. Choose the version to install.')
    if os.geteuid() != 0 or not os.path.ismount('/data'):
        raise ValueError('Mounted persistent DATA and administrator privileges are required')
    version, held = installed_package()
    if version is None:
        raise Refusal('Tailscale is not installed on this sensor')
    if held:
        raise Refusal('Tailscale is held (apt-mark hold tailscale). The console does not override a hold; '
                      'release it first.')
    current = upgrade_status()
    if current and current.get('state') in UPGRADE_RUNNING and \
            run('systemctl', 'is-active', '--quiet', UPGRADE_UNIT).returncode == 0:
        raise Refusal('A Tailscale upgrade is already running')
    report(state='starting', from_version=version, to_version=to)
    try:
        checked('systemd-run', '--quiet', '--collect', '--unit=' + UPGRADE_UNIT, '--property=TimeoutStopSec=15s',
                HELPER, 'upgrade-job', *(['--to', to] if to else []))
    except ValueError:
        report(state='failed', from_version=version, to_version=to, error='The upgrade job could not be started. Nothing was changed.')
        raise
    return upgrade_status()


def apt_install(deb):
    result = run('apt-get', 'install', '-y', '--allow-downgrades', '--no-remove', '--no-install-recommends', str(deb),
                 timeout=900, env=dict(DEBIAN_FRONTEND='noninteractive'))
    if result.returncode:
        raise Refusal(f'apt could not install {deb.name}')


def restart(before):
    # Only what was running is restarted; enablement is never changed here.
    if before['active']:
        run('systemctl', 'restart', UNIT, timeout=60)


def keep_current(version, architecture):
    """The exact .deb of the installed version, on DATA: what a failed upgrade goes back to."""
    import wc_userlayer as layer
    name = deb_name(version, architecture)
    for directory in (layer.DEBS, PACKAGE_CACHE, Path('/var/cache/apt/archives')):
        if (directory / name).is_file() and layer.matches_installed(directory / name, PACKAGE, version, architecture):
            return directory / name
    PACKAGE_CACHE.mkdir(parents=True, exist_ok=True)
    run('apt-get', 'download', f'{PACKAGE}={version}', cwd=PACKAGE_CACHE, timeout=600)
    if (PACKAGE_CACHE / name).is_file() and layer.matches_installed(PACKAGE_CACHE / name, PACKAGE, version, architecture):
        return PACKAGE_CACHE / name
    (PACKAGE_CACHE / name).unlink(missing_ok=True)
    raise Refusal(f'A copy of the installed Tailscale {version} could not be kept, so a failed upgrade would '
                  'have nothing to go back to. Nothing was changed.')


def candidate(to):
    """The version to install, from the configured package sources (apt's signed indexes)."""
    if run('apt-get', 'update', timeout=600).returncode:
        raise Refusal('The package lists could not be updated. Check Internet access; nothing was changed.')
    if to is not None:
        offered = [line.split('|')[1].strip() for line in run('apt-cache', 'madison', PACKAGE).stdout.splitlines()
                   if line.count('|') >= 2]
        if to not in offered:
            raise Refusal(f'Tailscale {to} is not offered by this sensor\'s package sources. Nothing was changed.')
        return to
    found = re.search(r'^\s*Candidate:\s*(\S+)', run('apt-cache', 'policy', PACKAGE).stdout, re.M)
    if not found or found[1] == '(none)':
        raise Refusal('No package source on this sensor offers Tailscale. Nothing was changed.')
    return found[1]


def download(version, architecture):
    target = PACKAGE_CACHE / deb_name(version, architecture)
    PACKAGE_CACHE.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    # apt-get download checks the file against the signed index, as any install does.
    fetched = run('apt-get', 'download', f'{PACKAGE}={version}', cwd=PACKAGE_CACHE, timeout=900)
    fields = run('dpkg-deb', '--show', '--showformat=${Package}\t${Version}\t${Architecture}', str(target)) \
        if target.is_file() else None
    if fetched.returncode or fields is None or fields.stdout != f'{PACKAGE}\t{version}\t{architecture}':
        target.unlink(missing_ok=True)
        raise Refusal(f'Tailscale {version} could not be downloaded. Nothing was changed.')
    return target


def upgrade_job(to=None, wait=HEALTH_WAIT):
    """The transient unit's work. Every outcome ends in one result JSON (live and on DATA)."""
    before = dict(version=None)
    result = dict(state='failed')
    try:
        with exclusive():
            before = snapshot()
            if before['version'] is None:
                raise Refusal('Tailscale is not installed on this sensor')
            steps = dict(from_version=before['version'], to_version=to)
            report(state='preparing', **steps)
            architecture = checked('dpkg', '--print-architecture').stdout.strip()
            version = candidate(to)
            steps['to_version'] = version
            if version == before['version']:
                result = dict(state='unchanged', version=version, **steps,
                              detail=f'Tailscale {version} is already installed')
                return result
            previous = keep_current(before['version'], architecture)
            report(state='downloading', **steps)
            target = download(version, architecture)
            report(state='installing', **steps)
            apt_install(target)
            restart(before)
            report(state='checking', **steps)
            reason, _ = wait_healthy(before, wait) if before['active'] else (None, None)
            if reason is None and installed_package()[0] != version:
                reason = f'Tailscale {installed_package()[0] or "(none)"} is installed, not {version}'
            if reason is None:
                settings, _ = read_settings()
                if settings['version_policy'].startswith('pinned:'):
                    write_settings(dict(settings, version_policy='pinned:' + version))
                result = dict(state='upgraded', version=version, **steps,
                              detail=f'Tailscale {version} installed' + (
                                  '; it reconnected to the same control server' if before['active'] else
                                  '; the service was not running before and was left stopped'))
                return result
            report(state='reverting', error=reason, **steps)
            reverted = None
            try:
                apt_install(previous)
                restart(before)
                reverted, _ = wait_healthy(before, wait) if before['active'] else (None, None)
                if installed_package()[0] != before['version']:
                    reverted = 'the previous version is not installed'
            except ValueError as error:
                reverted = str(error) if isinstance(error, Refusal) else 'the previous version could not be reinstalled'
            result = dict(state='reverted' if reverted is None else 'revert_failed', version=installed_package()[0],
                          **steps, error=f'Tailscale {version} failed its health check: {reason}' + (
                              f'; Tailscale {before["version"]} was reinstalled' if reverted is None
                              else f'; going back to {before["version"]} also failed: {reverted}'))
            return result
    except Refusal as error:
        result = dict(state='failed', from_version=before.get('version'), to_version=to, error=str(error))
    except (ValueError, OSError, subprocess.SubprocessError):
        result = dict(state='failed', from_version=before.get('version'), to_version=to,
                      error='The upgrade could not run. Nothing was changed; check that no other maintenance is running.')
    finally:
        report(**result)
        try:
            atomic(ROOT / 'upgrade.json', json.dumps(dict(result, time=time.time())) + '\n')
            wc_integrations.audit('owner', 'tailscale.upgrade', str(result.get('to_version') or ''), result['state'])
        except (OSError, ValueError):
            pass
    return result


# Where a phone puts a settings or auth-key file (SFTP as the sensor login)
# before `sudo -n wc-tailscale settings set --file PATH [--auth-key-file PATH]`.
RELAY = Path('/data/home/wlanpi')
RELAY_LIMIT = 65536


def relay_read(path):
    """The bytes of a regular file directly in RELAY, on DATA, never through a link."""
    path = Path(path)
    if path.parent != RELAY or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', path.name):
        raise Refusal(f'Copy the file into {RELAY} and name it there (letters, digits, dots, dashes)')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refusal(f'{path.name} is not a readable regular file in {RELAY}') from None
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        import stat
        if not stat.S_ISREG(info.st_mode) or info.st_size > RELAY_LIMIT:
            raise Refusal(f'{path.name} must be a regular file of at most {RELAY_LIMIT // 1024} KiB')
        return stream.read(RELAY_LIMIT + 1)[:RELAY_LIMIT]


def settings_from_file(path, auth_key_file=None, clear_auth_key=False):
    """The phones' form of PUT /integrations/tailscale/settings.

    The settings file is a schema-1 settings.json, complete or partial. The auth
    key travels in its own file, which is deleted once read, valid or not, so it
    never lingers in the login's home; it is kept only as the 0600 auth-key.
    """
    key = None
    if auth_key_file is not None:
        source = Path(auth_key_file)
        try:
            key = relay_read(source).decode('ascii', 'replace').strip()
        finally:
            if source.parent == RELAY:
                source.unlink(missing_ok=True)        # a link itself, never its target
        valid_auth_key(key)
    try:
        value = json.loads(relay_read(path))
    except ValueError:
        raise Refusal('The settings file is not JSON') from None
    if not isinstance(value, dict) or value.get('schema') != SETTINGS_SCHEMA:
        raise Refusal(f'The settings file must be an object with "schema": {SETTINGS_SCHEMA}')
    changes = {k: v for k, v in value.items() if k not in ('schema', 'auth_key_set')}
    if 'auth_key' in changes:
        raise Refusal('Put the auth key in its own file and pass it with --auth-key-file')
    return configure(changes, key, clear_auth_key)


def settings_show():
    settings, problem = read_settings()
    return dict(schema=SETTINGS_SCHEMA, **public(settings), settings_error=problem)


def main():
    import argparse
    import sys
    action = sys.argv[1:]
    if action in (['status'], ['status', '--login']):
        # --login adds the sign-in link: the phones are the owner, as the console is.
        print(json.dumps(status(include_login=action == ['status', '--login'])))
    elif action == ['baseline']:
        print(json.dumps(baseline()))
    elif action[:1] == ['health']:
        parser = argparse.ArgumentParser(prog='wc-tailscale health')
        parser.add_argument('--control-url', required=True)
        parser.add_argument('--wait', type=int, default=90)
        options = parser.parse_args(action[1:])
        results = health(options.control_url, options.wait)
        for name, ok, detail in results:
            print(f'{name}\t{"ok" if ok else "FAIL"}\t{detail}')
        if not all(ok for _, ok, _ in results):
            raise SystemExit(1)
    elif action == ['settings', 'show']:
        print(json.dumps(settings_show()))
    elif action[:2] == ['settings', 'set']:
        parser = argparse.ArgumentParser(prog='wc-tailscale settings set')
        parser.add_argument('--file', required=True)
        parser.add_argument('--auth-key-file')
        parser.add_argument('--clear-auth-key', action='store_true')
        options = parser.parse_args(action[2:])
        print(json.dumps(settings_from_file(options.file, options.auth_key_file, options.clear_auth_key)))
    elif action[:1] in (['upgrade'], ['upgrade-job']):
        parser = argparse.ArgumentParser(prog='wc-tailscale ' + action[0])
        parser.add_argument('--to')
        options = parser.parse_args(action[1:])
        if action[0] == 'upgrade':
            print(json.dumps(upgrade(options.to)))
        else:
            result = upgrade_job(options.to)
            print(json.dumps(result))
            if result['state'] not in ('upgraded', 'unchanged'):
                raise SystemExit(1)
    elif action == ['upgrade-status']:
        print(json.dumps(upgrade_status()))
    elif action in (['connect'], ['disconnect'], ['logout']):
        print(json.dumps(control(action[0])))
    elif action[:2] == ['adopt', '--mode'] and len(action) == 3:
        print(json.dumps(control('adopt', action[2])))
    else:
        raise Refusal('usage: wc-tailscale status [--login] | settings show | settings set --file PATH '
                      '[--auth-key-file PATH] [--clear-auth-key] | connect | disconnect | logout | '
                      'adopt --mode manage_myself|commander | upgrade [--to VERSION] | upgrade-status | '
                      'baseline | health --control-url URL [--wait SECONDS]')


def cli():
    try:
        main()
    except Refusal as error:
        raise SystemExit('Tailscale: ' + str(error))
    except (ValueError, OSError):
        raise SystemExit('Tailscale request failed; inspect the owner console for status')


if __name__ == '__main__':
    cli()

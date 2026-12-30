"""Select a signed updater prerequisite or image from measured runtime state.

This only chooses an offer. The existing stage/install helpers remain the trust
boundary, including the exact source/target kernel guards and owner-file checks.
"""
import copy
import re
from urllib.parse import urlsplit

PRODUCT = 'wlan-commander-sensor'


def artifact(value, version, suffix):
    if not isinstance(value, dict) or value.get('version') != version:
        raise ValueError('transition artifact version mismatch')
    for key in ('download_url', 'sig_url'):
        url = value.get(key)
        if (not isinstance(url, str) or len(url) > 2048 or not re.fullmatch(
                r'https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?/[^\s#]*', url)):
            raise ValueError('transition artifact URL missing')
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                or parsed.password or parsed.fragment):
            raise ValueError('transition artifact requires an HTTPS URL')
    if not urlsplit(value['download_url']).path.endswith(suffix):
        raise ValueError('transition artifact type mismatch')
    if not re.fullmatch(r'[0-9a-fA-F]{64}', str(value.get('sha256', ''))):
        raise ValueError('transition artifact digest missing')
    size = value.get('size_bytes')
    if type(size) is not int or not 0 < size <= 16 * 1024**3:
        raise ValueError('transition artifact size missing')
    return value


FIELD = 'kernel_bridge'


def select_catalogue(catalogue, context):
    """Return a copy with this device's next artifact, or refuse missing evidence.

    Only a unit that is upgrading from a bridge source version on the source
    kernel is routed. Every other unit, and every catalogue without a bridge,
    gets the catalogue unchanged and the ordinary version and minimum checks.
    The field is `kernel_bridge` because updaters from 2.1.38 to 2.1.42 read
    `kernel_transition` as applying to every unit and refuse the target-kernel
    units it was never meant for.
    """
    entry = catalogue.get(PRODUCT)
    if not isinstance(entry, dict) or FIELD not in entry:
        return catalogue
    route = entry[FIELD]
    sources = route.get('source_versions') if isinstance(route, dict) else None
    if (not isinstance(context, dict) or context.get('product') != PRODUCT
            or not isinstance(sources, list)
            or context.get('installed_version') not in [s for s in sources if isinstance(s, str)]):
        return catalogue
    boards = route.get('qualified_boards')
    if isinstance(boards, list) and context.get('board') not in boards:
        # Not upgradable over the air from here; the ordinary minimum explains why.
        return catalogue
    if type(route.get('schema')) is not int or route['schema'] != 1:
        raise ValueError('unsupported kernel bridge description')
    version = entry.get('version')
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', version):
        raise ValueError('bridge target version is not ordered')
    prerequisite = artifact(route.get('prerequisite'), version, '.deb')
    image = artifact(route.get('image'), version, '.img.xz')
    if (not all(isinstance(s, str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', s) for s in sources)
            or not isinstance(boards, list) or not boards
            or not all(isinstance(b, str) and b for b in boards)):
        raise ValueError('bridge source/board allowlist missing')
    source, target = route.get('source_kernel'), route.get('target_kernel')
    if not all(isinstance(k, str) and k and len(k) <= 128 for k in (source, target)) or source == target:
        raise ValueError('bridge kernel pair missing')
    if (type(context.get('schema')) is not int or context['schema'] != 1
            or context.get('ab') is not True
            or context.get('active') not in ('A', 'B')
            or context.get('active') != context.get('default')):
        raise ValueError('finish the current trial or obtain a supported runtime report')
    live, release, runtime = (context.get(k) for k in
                              ('live_kernel', 'release_kernel', 'runtime_kernel'))
    if live != source or release != source:
        raise ValueError('installed image/kernel combination is not qualified for this bridge')
    if runtime == source:
        selected, step = prerequisite, 'prerequisite'
    elif runtime == target:
        ready = context.get('updater_ready')
        if type(ready) is not bool:
            raise ValueError('updater installation completion could not be checked')
        selected, step = (image, 'image') if ready else (prerequisite, 'prerequisite')
    else:
        raise ValueError('installed updater contract is not supported')
    result = copy.deepcopy(catalogue)
    current = result[PRODUCT]
    for key in ('download_url', 'sig_url', 'sig_chain_url', 'sha256', 'size_bytes',
                'minimum_supported_version'):
        current.pop(key, None)
    current.update({key: selected[key] for key in
                    ('download_url', 'sig_url', 'sha256', 'size_bytes')})
    if selected.get('sig_chain_url'):
        current['sig_chain_url'] = selected['sig_chain_url']
    if selected.get('minimum_supported_version'):
        current['minimum_supported_version'] = selected['minimum_supported_version']
    current['transition_step'] = step
    return result


def runtime_context():
    import os
    from pathlib import Path
    import wc_ab
    import contract
    release = dict(line.split('=', 1) for line in
                   Path('/etc/wlan-commander-release').read_text().splitlines() if '=' in line)
    boot = wc_ab.boot_state()
    ready = False
    try:
        import wc_userlayer
        files = wc_userlayer.bridge_runtime_files(Path('/'))
        ready = bool(files) and all(wc_userlayer.bridge_runtime_file(Path('/')/name, info)
                                    for name, info in files.items())
    except (ImportError, AttributeError, OSError, ValueError, TypeError):
        pass
    return dict(schema=1, product=release.get('WC_PRODUCT'),
                installed_version=release.get('WC_VERSION'),
                release_kernel=release.get('WC_KERNEL'), live_kernel=os.uname().release,
                runtime_kernel=contract.KERNEL, board=boot['board'], ab=boot['ab'],
                active=boot['active_set'], default=boot['default_set'], updater_ready=ready)

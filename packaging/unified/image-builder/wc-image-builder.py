#!/usr/bin/env python3
"""Tier (b) image builder prototype: the signed factory image plus a first-boot card bundle.

    bundle    request.json -> a card directory (WC-CONF.TXT, optional WC-SEED.TXT,
              wc-wifi.txt, WC-PKGS.TAR). Pure validation and file writing.
    assemble  verify the base .img.xz against the release public key, then write the card
              directory into CONFIGFS (bytes 32-48 MiB) by re-encoding only the xz blocks
              that cover it. Nothing outside CONFIGFS changes; no key is involved.
    inspect   list and hash the CONFIGFS files of an assembled .img.xz.
    verify    decompress base and assembled side by side and prove they are byte-identical
              outside CONFIGFS (full and masked sha256 of both).

No private key is ever read: the base signature is checked with a PUBLIC key, and the
output is deliberately unsigned because it holds the owner's own settings. Nothing is uploaded.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import threading

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fat16  # noqa: E402
import wc_config_bundle as bundle  # noqa: E402
import xz_splice  # noqa: E402

MIB = 1024 * 1024
CONFIG_START = 32 * MIB      # layout.partitions()[0]: CONFIGFS, p1
CONFIG_BYTES = 16 * MIB
CARD_FILES = (bundle.SEED_NAME, bundle.WIFI_NAME, bundle.CONF_NAME, bundle.PKGS_NAME)
BASE32 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(8 * MIB), b''):
            digest.update(block)
    return digest.hexdigest()


def verify_signature(path, signature, public_key):
    result = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(public_key),
                             '-signature', str(signature), str(path)], capture_output=True, timeout=600)
    if result.returncode:
        raise SystemExit('base image signature did not verify: ' + result.stdout.decode(errors='replace')
                         + result.stderr.decode(errors='replace'))
    return True


# bundle ------------------------------------------------------------------------------
def packages_tar(catalogue, catalogue_sig, debs):
    """Deterministic ustar: catalogue.json, catalogue.sig and <sha256>.deb members only."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w', format=tarfile.USTAR_FORMAT) as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime, info.uid, info.gid = len(data), 0o644, 0, 0, 0
            tar.addfile(info, io.BytesIO(data))
        add('catalogue.json', catalogue)
        add('catalogue.sig', catalogue_sig)
        for data in debs:
            add(hashlib.sha256(data).hexdigest() + '.deb', data)
    return out.getvalue()


def cmd_bundle(args):
    request = json.loads(Path(args.request).read_text())
    allowed = {'release', 'boards', 'hostname', 'timezone', 'regulatory_country',
               'ssh_authorized_keys', 'packages', 'management_wifi', 'setup_code',
               'disable_onboard_bluetooth'}
    unknown = set(request) - allowed
    if unknown:
        raise SystemExit('unknown request fields: ' + ', '.join(sorted(unknown)))
    if getattr(args, 'disable_onboard_bluetooth', False):
        request['disable_onboard_bluetooth'] = True
    out = Path(args.out_dir)
    out.mkdir(mode=0o700)
    files = {}
    conf = {k: v for k, v in request.items() if k not in ('management_wifi', 'setup_code', 'packages')}
    conf['schema'] = bundle.SCHEMA
    wanted = request.get('packages', [])
    if wanted:
        if not args.catalogue:
            raise SystemExit('packages need --catalogue, --catalogue-sig and --deb files')
        catalogue = Path(args.catalogue).read_bytes()
        entries = bundle.validate_catalogue(json.loads(catalogue), request['release'])
        by_name = {e['name']: e for e in entries.values()}
        debs = {hashlib.sha256(p.read_bytes()).hexdigest(): p.read_bytes() for p in map(Path, args.deb or [])}
        conf['packages'] = []
        chosen = []
        for name in wanted:
            entry = by_name.get(name)
            if entry is None or entry['sha256'] not in debs:
                raise SystemExit('package not in catalogue or its .deb not supplied: ' + name)
            conf['packages'].append({k: entry[k] for k in ('name', 'version', 'sha256')})
            chosen.append(debs[entry['sha256']])
        files[bundle.PKGS_NAME] = packages_tar(catalogue, Path(args.catalogue_sig).read_bytes(), chosen)
    files[bundle.CONF_NAME] = bundle.seal(conf)
    wifi = request.get('management_wifi')
    if wifi:
        if not set(request['boards']) <= set(bundle.MANAGEMENT_WIFI_BOARDS):
            raise SystemExit('management Wi-Fi is only used on ' + ', '.join(bundle.MANAGEMENT_WIFI_BOARDS))
        files[bundle.WIFI_NAME] = bundle.wifi_file(wifi['ssid'], wifi.get('passphrase'))
    code = request.get('setup_code')
    if code == 'generate':
        code = ''.join(secrets.choice(BASE32) for _ in range(26))
        if not args.code_record:
            raise SystemExit('a generated setup code needs --code-record (an off-card path)')
        fd = os.open(args.code_record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(code + '\n')
    if code:
        files[bundle.SEED_NAME] = bundle.seed_file(code)
    for name, data in files.items():
        fd = os.open(out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
    total = sum(len(d) for d in files.values())
    print(json.dumps(dict(card_dir=str(out), files={n: len(d) for n, d in sorted(files.items())},
                          bytes=total), indent=2))


# assemble ----------------------------------------------------------------------------
def read_card(card_dir):
    files = {}
    for path in sorted(Path(card_dir).iterdir()):
        if path.name not in CARD_FILES or not path.is_file() or path.is_symlink():
            raise SystemExit('unexpected card file: ' + path.name)
        files[path.name] = path.read_bytes()
    if bundle.CONF_NAME not in files:
        raise SystemExit('card directory has no ' + bundle.CONF_NAME)
    return files


def cmd_assemble(args):
    files = read_card(args.card_dir)
    conf = bundle.load(files[bundle.CONF_NAME])
    if conf['release'] != args.release:
        raise SystemExit(f"bundle is for {conf['release']}, base is {args.release}")
    if not set(conf['boards']) <= set(bundle.FACTORY_BOARDS):
        raise SystemExit('the factory image does not carry: ' + ', '.join(sorted(set(conf['boards']) - set(bundle.FACTORY_BOARDS))))
    verify_signature(args.base, args.base_sig, args.public_key)
    region = xz_splice.read_range(args.base, CONFIG_START, CONFIG_BYTES)
    volume = fat16.Volume(region)
    before = volume.names()
    for name in CARD_FILES:  # fixed order, so the same inputs give the same bytes
        if name in files:
            volume.create(name, files[name])
    patched = volume.bytes()
    for name, data in files.items():  # read back through a fresh parse of the new bytes
        if fat16.Volume(patched).read(name) != data:
            raise SystemExit('CONFIGFS readback differs for ' + name)
    splice = xz_splice.splice(args.base, args.out, CONFIG_START, patched)
    receipt = dict(
        schema=1, status='ASSEMBLED_UNSIGNED_CONFIGURED_IMAGE', tier='b',
        release=args.release,
        base=dict(path=Path(args.base).name, sha256=sha256_file(args.base), signature_verified=True,
                  public_key_sha256=sha256_file(args.public_key)),
        output=dict(path=Path(args.out).name, sha256=splice['output_sha256'], bytes=os.path.getsize(args.out)),
        configfs=dict(offset=CONFIG_START, bytes=CONFIG_BYTES, files_before=before,
                      sha256_before=hashlib.sha256(region).hexdigest(),
                      sha256_after=hashlib.sha256(patched).hexdigest()),
        # Names, sizes and digests only: wc-wifi.txt and WC-SEED.TXT hold secrets.
        card_files={n: dict(bytes=len(d), sha256=hashlib.sha256(d).hexdigest()) for n, d in sorted(files.items())},
        xz=dict(blocks_total=splice['blocks_total'], blocks_replaced=splice['blocks_replaced'],
                decoded_bytes=splice['decoded_bytes'], uncompressed_bytes=splice['uncompressed_bytes']),
        output_signed=False)
    Path(args.receipt).write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt, indent=2))


def cmd_inspect(args):
    volume = fat16.Volume(xz_splice.read_range(args.image, CONFIG_START, CONFIG_BYTES))
    result = {}
    for name in volume.names():
        if volume.is_folder(name):       # EFI, with the loader of the boards that start by UEFI
            result[name] = dict(folder=True)
            continue
        data = volume.read(name)
        result[name] = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    if args.show_conf and volume.read(bundle.CONF_NAME) is not None:
        result[bundle.CONF_NAME]['document'] = bundle.load(volume.read(bundle.CONF_NAME))
    print(json.dumps(dict(free_bytes=volume.free_bytes(), files=result), indent=2))


# verify ------------------------------------------------------------------------------
def _hash_stream(path, out):
    full, masked = hashlib.sha256(), hashlib.sha256()
    position = 0
    process = subprocess.Popen(['xz', '-dc', '-T0', str(path)], stdout=subprocess.PIPE)
    for chunk in iter(lambda: process.stdout.read(8 * MIB), b''):
        full.update(chunk)
        lo, hi = max(position, CONFIG_START), min(position + len(chunk), CONFIG_START + CONFIG_BYTES)
        if lo < hi:
            chunk = chunk[:lo - position] + bytes(hi - lo) + chunk[hi - position:]
        masked.update(chunk)
        position += len(chunk)
    if process.wait():
        out['error'] = 'xz failed'
    out.update(bytes=position, sha256=full.hexdigest(), sha256_configfs_masked=masked.hexdigest())


def cmd_verify(args):
    results = {'base': {}, 'assembled': {}}
    threads = [threading.Thread(target=_hash_stream, args=(p, results[k]))
               for k, p in (('base', args.base), ('assembled', args.assembled))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    checks = dict(
        decompressed=not any('error' in r for r in results.values()),
        same_length=results['base']['bytes'] == results['assembled']['bytes'],
        identical_outside_configfs=results['base']['sha256_configfs_masked'] == results['assembled']['sha256_configfs_masked'],
        configfs_changed=results['base']['sha256'] != results['assembled']['sha256'])
    if args.expect_base_raw:
        checks['base_raw_matches_release_receipt'] = results['base']['sha256'] == args.expect_base_raw
    report = dict(results=results, checks=checks, passed=all(checks.values()))
    if args.receipt:
        Path(args.receipt).write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    if not report['passed']:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('bundle')
    p.add_argument('--request', required=True)
    p.add_argument('--out-dir', required=True)
    p.add_argument('--catalogue')
    p.add_argument('--catalogue-sig')
    p.add_argument('--deb', action='append')
    p.add_argument('--code-record', help='off-card file for a generated setup code (mode 0600, exclusive)')
    p.add_argument('--disable-onboard-bluetooth', action='store_true',
                   help='Disable onboard Bluetooth (advanced option: adds dtoverlay=disable-bt and disables BT runtime services)')
    p.set_defaults(func=cmd_bundle)
    p = sub.add_parser('assemble')
    for name in ('base', 'base-sig', 'public-key', 'card-dir', 'release', 'out', 'receipt'):
        p.add_argument('--' + name, required=True)
    p.set_defaults(func=cmd_assemble)
    p = sub.add_parser('inspect')
    p.add_argument('--image', required=True)
    p.add_argument('--show-conf', action='store_true')
    p.set_defaults(func=cmd_inspect)
    p = sub.add_parser('verify')
    p.add_argument('--base', required=True)
    p.add_argument('--assembled', required=True)
    p.add_argument('--expect-base-raw')
    p.add_argument('--receipt')
    p.set_defaults(func=cmd_verify)
    args = parser.parse_args()
    try:
        args.func(args)
    except (bundle.BundleError, fat16.FatError, xz_splice.XzFormatError) as error:
        raise SystemExit(f'{args.command}: {error}')


if __name__ == '__main__':
    main()

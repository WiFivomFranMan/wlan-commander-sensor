#!/usr/bin/env python3
"""Install the shared runtime into a marked, offline Trixie root filesystem."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import console_artifacts
import radius_artifacts
import c5_tools
import qualcomm_sdr
import wideband_artifacts
import wifi_firmware
import contract
import panel_line
import release_metadata
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'runtime'))
import wc_parts

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

# Cubie A7Z: no onboard Ethernet, so the onboard AIC8800 is the management link
# (usb0 still serves the attached computer). Matched on the board, so no other board's names or DHCP change.
# Its routes sit above networkd's default metric of 1024, so a USB Ethernet adapter on 10-ethernet wins the default route.
# Module-level so the A7Z test-image builder installs exactly these bytes.
A7Z_MATCH = 'Firmware=device-tree-compatible(radxa,cubie-a7z)\n'
A7Z_MANAGEMENT_LINK = '[Match]\nDriver=aic8800_fdrv\n' + A7Z_MATCH + '\n[Link]\nName=wcmgmt0\n'
A7Z_MANAGEMENT_NETWORK = ('[Match]\nName=wcmgmt0\n' + A7Z_MATCH + '\n[Link]\nRequiredForOnline=no\n\n[Network]\nDHCP=yes\n'
                          '\n[DHCPv4]\nRouteMetric=2048\n\n[IPv6AcceptRA]\nRouteMetric=2048\n')
A7S_MATCH = 'Firmware=device-tree-compatible(radxa,cubie-a7s)\n'
A7S_MANAGEMENT_LINK = '[Match]\nDriver=aic8800_fdrv\n' + A7S_MATCH + '\n[Link]\nName=wcmgmt0\n'
A7S_MANAGEMENT_NETWORK = ('[Match]\nName=wcmgmt0\n' + A7S_MATCH + '\n[Link]\nRequiredForOnline=no\n\n[Network]\nDHCP=yes\n'
                          '\n[DHCPv4]\nRouteMetric=2048\n\n[IPv6AcceptRA]\nRouteMetric=2048\n')


def monitor_for_unified(source):
    """Keep boot creation down without rewriting the explicit capture up case."""
    creates = list(re.finditer(r'^create\)\n', source, re.M))
    ups = list(re.finditer(r'^up\)\n', source, re.M))
    if len(creates) != 1 or len(ups) != 1 or creates[0].end() >= ups[0].start():
        raise ValueError('monitor create/up case boundaries changed')
    start, end = creates[0].end(), ups[0].start()
    create = source[start:end]
    needle = '    ip link set "$MON" up\n    iw dev "$MON" info | sed -n \'1,6p\''
    if create.count(needle) != 1:
        raise ValueError('monitor create source changed')
    return source[:start] + create.replace(needle, '    # Leave newly created boot monitors down; the app raises them for capture.\n    iw dev "$MON" info | sed -n \'1,6p\'') + source[end:]


# Files of functions that are no longer offered. A release is made from the finished root of the one before it.
WITHDRAWN = ('usr/local/lib/wc-unified/wc_radius_metering.py',)


def remove_withdrawn(root):
    for name in WITHDRAWN:
        path = Path(root) / name
        path.unlink(missing_ok=True)
        for compiled in (path.parent / '__pycache__').glob(path.stem + '.*'):
            compiled.unlink()


def install(root, version='2.0.0', kit_stage=None, qualcomm_stage=None, *, line):
    if line not in ('stable', 'beta'):
        raise ValueError('the line of an image is stable or beta')
    contract.label(version)              # refuses what the update contract could not carry
    root = root.resolve()
    if root == Path('/') or not (root / '.wc-v2-offline-root').is_file():
        raise ValueError('offline root marker required')
    with (root / '.wc-package-build.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _install(root, version, kit_stage=kit_stage, qualcomm_stage=qualcomm_stage, line=line)


def _install(root, version='2.0.0', kit_stage=None, qualcomm_stage=None, *, line):
    console_artifacts.verify()
    radius_artifacts.verify(root)
    wideband_artifacts.verify(kit_stage=kit_stage)
    qualcomm_sdr.verify(qualcomm_stage)
    import sys
    sys.path.insert(0, str(HERE/'runtime'))
    import wc_c5_firmware
    wc_c5_firmware.verify(HERE/'vendor/c5')
    root = root.resolve()
    if root == Path('/') or not (root / '.wc-v2-offline-root').is_file():
        raise ValueError('offline root marker required')
    if 'VERSION_CODENAME=trixie' not in (root / 'etc/os-release').read_text():
        raise ValueError('Trixie root required')
    wideband_artifacts.install(root, kit_stage=kit_stage)
    qualcomm_sdr.install(root, qualcomm_stage)
    # A release starts from the finished root of the one before it: every overlay file is put in again, and the
    # steps below change or switch off some of them.
    import overlay_files
    overlay_files.install(root)
    monitor = monitor_for_unified((REPO / 'userpatches/overlay/usr/local/sbin/wc-monitor').read_text())

    def put(source, target, mode=0o755):
        dest = root / target.lstrip('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        shutil.copyfile(source, dest)
        dest.chmod(mode)

    def write(target, value, mode=0o644):
        dest = root / target.lstrip('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        dest.write_text(value)
        dest.chmod(mode)

    def link(target, value):
        dest = root / target.lstrip('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        dest.symlink_to(value)

    def chroot(*args):
        subprocess.run(['chroot', root, *args], check=True)

    import clock_runtime
    clock_runtime.install(root)
    # The image is the update unit: no unattended Debian upgrades (apt_timers).
    import apt_timers
    apt_timers.install(root)
    import boot_journal
    boot_journal.install(root)

    # Before anything else is installed: a root derived from an image that
    # still carried the Grafana/Prometheus packages loses them here.
    import monitoring_addon
    print(json.dumps({k: v for k, v in monitoring_addon.strip_root(root).items() if k != 'needed'}))
    import retired_packages
    print(json.dumps({k: v for k, v in retired_packages.strip_root(root).items() if k != 'needed'}))

    # Install and verify the pinned package before adding its runtime hooks.
    subprocess.run(['python3', HERE/'install-tailscale.py', root], check=True)

    # This only enables the profile selector. Xorg/Chromium start after an owner
    # explicitly selects the supported panel and its calibrated boot DT matches.
    subprocess.run(['python3', HERE/'install-touch-runtime.py', root], check=True)

    # The pinned RPi distribution supplies the same BCM4345C0 firmware for
    # Pi 4 and Pi 5. Older roots only had the Pi 4 filename, leaving Pi 5 on
    # unpatched controller ROM. Never obtain firmware from a live sensor.
    bluetooth_firmware = root/'usr/lib/firmware/brcm/BCM4345C0.raspberrypi,4-model-b.hcd'
    if hashlib.sha256(bluetooth_firmware.read_bytes()).hexdigest() != '51c45e77ddad91a19e96dc8fb75295b2087c279940df2634b23baf71b6dea42c':
        raise ValueError('Pinned BCM4345C0 Bluetooth firmware mismatch')
    for name, expected in {'BCM-LEGAL.txt':'092aaac7a0743f6e98ef224dfd68cac7554aa267581121fadcace8599b7d29dd',
                           'copyright':'611b9f690d41e3cb200d66b1c9c5b23172be40d1f6ca4e59efb2b8232c476ad3'}.items():
        if hashlib.sha256((root/'usr/share/doc/wc-pi4-bluetooth'/name).read_bytes()).hexdigest() != expected:
            raise ValueError('Pinned Bluetooth firmware notice mismatch')
    put(bluetooth_firmware, '/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,4-compute-module.hcd', 0o644)
    put(bluetooth_firmware, '/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,5-model-b.hcd', 0o644)
    put(bluetooth_firmware, '/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,5-compute-module.hcd', 0o644)

    for name in ('contract.py', 'layout.py', 'board_profile.py', 'storage_plan.py'):
        put(HERE / name, '/usr/local/lib/wc-unified/' + name, 0o644)
    put(HERE / 'runtime/wc_ab.py', '/usr/local/lib/wc-unified/wc_ab.py')
    put(HERE / 'runtime/wc_storage_boot.py', '/usr/local/lib/wc-unified/wc_storage_boot.py', 0o644)
    put(HERE / 'runtime/wc_update_route.py', '/usr/local/lib/wc-unified/wc_update_route.py', 0o644)
    put(HERE / 'runtime/wc_bridge_install.py', '/usr/local/lib/wc-unified/wc_bridge_install.py', 0o644)
    put(HERE / 'runtime/wc_storage_inspection.py', '/usr/local/lib/wc-unified/wc_storage_inspection.py', 0o644)
    put(HERE / 'runtime/wc_storage_transaction.py', '/usr/local/lib/wc-unified/wc_storage_transaction.py', 0o644)
    put(HERE / 'runtime/wc_storage_migration.py', '/usr/local/lib/wc-unified/wc_storage_migration.py', 0o644)
    put(HERE / 'runtime/wc_storage_backup.py', '/usr/local/lib/wc-unified/wc_storage_backup.py', 0o644)
    put(HERE / 'runtime/wc-storage-inspect', '/usr/local/sbin/wc-storage-inspect')
    for name in ('wc_eeprom.py', 'wc_eeprom_probe.py', 'wc_eeprom_guard.py'):
        put(HERE / 'runtime' / name, '/usr/local/lib/wc-unified/' + name)
    link('/usr/local/sbin/wc-eeprom', '/usr/local/lib/wc-unified/wc_eeprom.py')
    put(HERE / 'runtime/wc-eeprom-reconcile.service', '/etc/systemd/system/wc-eeprom-reconcile.service', 0o644)
    chroot('systemctl', 'enable', 'wc-eeprom-reconcile.service')
    for name in ('maintenance.tar', 'maintenance.tar.sig'):
        put(HERE / 'eeprom' / name, '/usr/share/wc-eeprom/' + name, 0o644)
    put(HERE / 'runtime/wc_resources.py', '/usr/local/lib/wc-unified/wc_resources.py', 0o644)
    put(HERE / 'runtime/wc_spool_stream.py', '/usr/local/bin/wc-spool-stream')
    put(HERE / 'runtime/wc_edge_stream.py', '/usr/local/bin/wc-edge-stream')
    put(HERE / 'runtime/wc-capture-spool', '/usr/local/bin/wc-capture-spool')
    link('/usr/local/sbin/wc-capture-spool', '/usr/local/bin/wc-capture-spool')
    put(HERE / 'runtime/wc-port-diag', '/usr/local/sbin/wc-port-diag')
    link('/usr/local/bin/wc-port-diag', '/usr/local/sbin/wc-port-diag')
    put(HERE / 'runtime/wc-wiretap', '/usr/local/sbin/wc-wiretap')
    link('/usr/local/bin/wc-wiretap', '/usr/local/sbin/wc-wiretap')
    put(HERE / 'runtime/wc_legacy_profiler.py', '/usr/local/lib/wc-unified/wc_legacy_profiler.py', 0o644)
    put(HERE / 'runtime/wc_api.py', '/usr/local/lib/wc-unified/wc_api.py', 0o644)
    put(HERE / 'runtime/wc_jobs.py', '/usr/local/lib/wc-unified/wc_jobs.py', 0o644)
    put(HERE / 'runtime/wc_capabilities.py', '/usr/local/lib/wc-unified/wc_capabilities.py', 0o644)
    # Without the Wi-Fi page, the file of 2.1.62 as it was released: no new code on the way into a Cubie.
    put(HERE / 'runtime' / wc_parts.management_file(), '/usr/local/lib/wc-unified/wc_management.py', 0o755)  # wc-management-wifi execs it
    link('/usr/local/sbin/wc-management-wifi', '/usr/local/lib/wc-unified/wc_management.py')
    put(HERE / 'runtime/wc-management-wifi.service', '/etc/systemd/system/wc-management-wifi.service', 0o644)
    chroot('systemctl', 'enable', 'wc-management-wifi.service')
    # The console's Wi-Fi page. Its service has no [Install]: only a change of network starts it.
    put(HERE / 'runtime/wc_wifi.py', '/usr/local/lib/wc-unified/wc_wifi.py', 0o644)
    put(HERE / 'runtime/wc-wifi-change.service', '/etc/systemd/system/wc-wifi-change.service', 0o644)
    put(HERE / 'runtime/wc-tools', '/usr/local/sbin/wc-tools')
    put(HERE / 'runtime/wc-tools.service', '/etc/systemd/system/wc-tools.service', 0o644)
    for name in ('wc_modes.py', 'wc_mode_plan.py', 'wc_panel_modes.py'):
        put(HERE / 'runtime' / name, '/usr/local/lib/wc-unified/' + name, 0o644)
    put(HERE / 'runtime/wc-modes.service', '/etc/systemd/system/wc-modes.service', 0o644)
    link('/etc/wlanpi-state', '/run/wc-board/mode')
    put(HERE / 'runtime/wc_scan.py', '/usr/local/lib/wc-unified/wc_scan.py', 0o644)
    put(HERE / 'runtime/wc_panel_tools.py', '/usr/local/lib/wc-unified/wc_panel_tools.py', 0o644)
    put(HERE / 'runtime/wc_panel_gpio.py', '/usr/local/lib/wc-unified/wc_panel_gpio.py', 0o644)
    put(HERE / 'runtime/wc_panel_setup.py', '/usr/local/lib/wc-unified/wc_panel_setup.py', 0o644)
    put(HERE / 'runtime/wc-pro-panel-bind', '/usr/local/sbin/wc-pro-panel-bind')
    for module in ('wc_legacy_streaming', 'wc_legacy_network'):
        put(HERE / ('runtime/' + module + '.py'), '/usr/local/lib/wc-unified/' + module + '.py', 0o644)
    put(HERE / 'runtime/wc_settings.py', '/usr/local/lib/wc-unified/wc_settings.py', 0o644)
    put(HERE / 'runtime/wc-settings.service', '/etc/systemd/system/wc-settings.service', 0o644)
    # Radio readiness: identity, regulatory unlock and tunable channels in /run, once per boot,
    # per wireless hardware change and per country change.
    put(HERE / 'runtime/wc_radio_readiness.py', '/usr/local/lib/wc-unified/wc_radio_readiness.py', 0o644)
    for name in ('wc-radio-readiness.service', 'wc-radio-readiness-retry.timer', 'wc-radio-readiness.path'):
        put(HERE / 'runtime' / name, '/etc/systemd/system/' + name, 0o644)
    put(HERE / 'runtime/90-wc-radio-readiness.rules', '/etc/udev/rules.d/90-wc-radio-readiness.rules', 0o644)
    chroot('systemctl', 'enable', 'wc-radio-readiness.path')
    link('/etc/wlanpi-fpms.conf', '/data/settings/fpms.conf')
    write('/etc/modprobe.d/wlanpi-regdomain.conf', '# Persistent country is restored by wc-settings.service.\n')
    regulatory = root / 'opt/wlanpi-common/wlanpi-reg-domain.sh'
    text = regulatory.read_text()
    old = 'REGDOMAIN_MODPROBE_FILE="/etc/modprobe.d/wlanpi-regdomain.conf"'
    new = 'REGDOMAIN_MODPROBE_FILE="/data/settings/regdomain.conf"'
    if old in text:
        if text.count(old) != 1:
            raise ValueError('pinned regulatory helper changed')
        regulatory.write_text(text.replace(old, new))
    elif new not in text:
        raise ValueError('missing persistent regulatory helper')
    write('/usr/bin/wlanpi-reg-domain',
          '#!/bin/sh\nif [ "$1" = set ]; then\n'
          '  exec /usr/local/sbin/wc-tools run --resource maintenance --owner "Regulatory setting" -- '
          '/opt/wlanpi-common/wlanpi-reg-domain.sh "$@"\nfi\n'
          'exec /opt/wlanpi-common/wlanpi-reg-domain.sh "$@"\n', 0o755)
    write('/usr/bin/wlanpi-timezone',
          '#!/bin/sh\nexec /usr/bin/python3 /usr/local/lib/wc-unified/wc_settings.py timezone "$@"\n', 0o755)
    write('/usr/bin/wlanpi-mode',
          '#!/bin/sh\nexec /usr/local/sbin/wc-tools mode-set --mode "$1"\n', 0o755)
    put(HERE / 'runtime/wc_network_info.py', '/usr/local/lib/wc-unified/wc_network_info.py', 0o644)
    put(HERE / 'runtime/wlanpi-networkinfo.service', '/etc/systemd/system/wlanpi-networkinfo.service', 0o644)
    write('/opt/wlanpi-common/networkinfo/ipconfig.sh',
          '#!/bin/sh\nexec /usr/bin/python3 /usr/local/lib/wc-unified/wc_network_info.py ipconfig\n', 0o755)
    put(HERE / 'runtime/wlanpi-fpms.service', '/etc/systemd/system/wlanpi-fpms.service', 0o644)
    for name in ('boot-info', 'update-alternate-partition', 'tryboot-alternate', 'commit-current-partition'):
        link('/usr/local/sbin/' + name, '/usr/local/lib/wc-unified/wc_ab.py')
    put(HERE / 'runtime/initramfs-data', '/etc/initramfs-tools/scripts/local-bottom/wc-data')
    put(HERE / 'runtime/initramfs-power', '/etc/initramfs-tools/scripts/init-top/wc-power')
    # A first stage that cannot go on says why, waits and restarts, so a failed update goes back by itself.
    # Without this it stops for good and leaves a root shell without a password on the console.
    write('/etc/initramfs-tools/conf.d/wc-panic', 'panic=30\n')
    put(HERE / 'runtime/wc-boot-generator', '/usr/lib/systemd/system-generators/wc-boot-generator')
    put(HERE / 'runtime/wc-board-setup', '/usr/local/sbin/wc-board-setup')
    put(HERE / 'runtime/wc-board-setup.service', '/etc/systemd/system/wc-board-setup.service', 0o644)
    put(HERE / 'runtime/wlanpi-core.service', '/etc/systemd/system/wlanpi-core.service', 0o644)
    put(HERE / 'runtime/wc-grow-data', '/usr/local/sbin/wc-grow-data')
    put(HERE / 'runtime/wc-grow-data.service', '/etc/systemd/system/wc-grow-data.service', 0o644)
    # First boot (fresh-image/v4): slot B is copied after boot, then root A grows.
    put(HERE / 'runtime/wc_slot_prepare.py', '/usr/local/lib/wc-unified/wc_slot_prepare.py')  # wc-prepare-slot execs it
    link('/usr/local/sbin/wc-prepare-slot', '/usr/local/lib/wc-unified/wc_slot_prepare.py')
    put(HERE / 'runtime/wc-prepare-slot.service', '/etc/systemd/system/wc-prepare-slot.service', 0o644)
    put(HERE / 'runtime/wc-trial-guard', '/usr/local/sbin/wc-trial-guard')
    put(HERE / 'runtime/wc-trial-guard.service', '/etc/systemd/system/wc-trial-guard.service', 0o644)
    if wc_parts.CRASH_LOG:
        put(HERE / 'runtime/wc-crash-log', '/usr/local/sbin/wc-crash-log')
        put(HERE / 'runtime/wc-crash-log.service', '/etc/systemd/system/wc-crash-log.service', 0o644)
    put(HERE / 'runtime/wc_first_boot.py', '/usr/local/lib/wc-unified/wc_first_boot.py')  # wc-first-boot execs it
    link('/usr/local/sbin/wc-first-boot', '/usr/local/lib/wc-unified/wc_first_boot.py')
    # The owner's card bundle (image builder tier (b)); one schema shared with the builder.
    put(HERE / 'image-builder/wc_config_bundle.py', '/usr/local/lib/wc-unified/wc_config_bundle.py', 0o644)
    put(HERE / 'runtime/wc_first_config.py', '/usr/local/lib/wc-unified/wc_first_config.py', 0o644)
    put(HERE / 'runtime/wc-first-config.service', '/etc/systemd/system/wc-first-config.service', 0o644)
    put(HERE / 'runtime/wlanpi-model', '/usr/bin/wlanpi-model')
    put(HERE / 'runtime/wc-persist-login', '/usr/local/sbin/wc-persist-login')
    put(HERE / 'runtime/wc_identity.py', '/usr/local/lib/wc-unified/wc_identity.py', 0o644)
    put(HERE / 'runtime/wc-identity-setup.service', '/etc/systemd/system/wc-identity-setup.service', 0o644)
    put(HERE / 'runtime/wc_portal.py', '/usr/local/lib/wc-unified/wc_portal.py', 0o644)
    for name in ('wc_slate7pro', 'wc_display_profiles', 'wc_orb', 'wc_console', 'wc_name', 'wc_results', 'wc_gateway', 'wc_capture', 'wc_live_spectrum', 'wc_usb_spectrum', 'wc_radius_config', 'wc_radius_api', 'wc_radius_native', 'wc_radius_inputs', 'wc_radius_probe', 'wc_radius_progress', 'wc_radius_system', 'wc_radius_cli', 'wc_radius_transfer_server', 'wc_c5', 'wc_c5_sdr', 'wc_c5_worker', 'wc_c5_rf', 'wc_c5_firmware', 'wc_c5_updater', 'wc_rf_approval',
                 'wc_integrations', 'wc_automation', 'wc_mqtt', 'wc_certificates', 'wc_standalone_api', 'wc_bluetooth', 'wc_bluetooth_agent', 'wc_bluetooth_identity',
                 'wc_runtime', 'wc_storage', 'wc_log_filters', 'wc_monitoring', 'wc_userlayer', 'wc_updates', 'wc_parts', 'wc_base_manifest', 'wc_handback'):
        put(HERE / 'runtime' / (name + '.py'), '/usr/local/lib/wc-unified/' + name + '.py', 0o644)
    c5_tools.install(root)
    write('/usr/local/bin/wc-radius', '#!/bin/sh\nexec /opt/wlanpi-core/bin/python /usr/local/lib/wc-unified/wc_radius_cli.py "$@"\n',0o755)
    link('/usr/local/bin/radius-compliance','/usr/local/bin/wc-radius')
    write('/usr/local/bin/wc-radius-transfer-server', '#!/bin/sh\nexec /opt/wlanpi-core/bin/python /usr/local/lib/wc-unified/wc_radius_transfer_server.py "$@"\n',0o755)
    put(HERE/'runtime/wc-c5-upgrade@.service', '/etc/systemd/system/wc-c5-upgrade@.service', 0o644)
    put(HERE/'runtime/rf-public-key.pem', '/usr/local/lib/wc-unified/rf-public-key.pem', 0o644)
    for name in (*wc_c5_firmware.FILES.values(), 'LICENSE-GPL-3.0'):
        put(HERE/'vendor/c5'/name, '/usr/share/wc-c5/'+name, 0o644)
    for name in ('wc-console-boot.service', 'wc-console-sample.service', 'wc-console-sample.timer', 'wc-name.service', 'wc-name.timer', 'wc-prometheus.service',
                 'wc-grafana.service', 'wc-automation.service', 'wc-mqtt.service', 'wc-certificates.service', 'wc-certificates.timer', 'wc-bluetooth.service', 'wc-bluetooth-identity.service'):
        put(HERE / 'runtime' / name, '/etc/systemd/system/' + name, 0o644)
    chroot('systemctl', 'enable', 'wc-console-boot.service', 'wc-console-sample.timer', 'wc-name.timer',
           'wc-automation.service', 'wc-mqtt.service', 'wc-certificates.timer', 'wc-bluetooth.service', 'wc-bluetooth-identity.service')
    put(HERE / 'runtime/90-wc-bluetooth.rules', '/etc/udev/rules.d/90-wc-bluetooth.rules', 0o644)
    # In /usr/lib, unlike the rule above: the initrd copies /etc's rules and has no firmware to test for.
    put(wifi_firmware.RULE_SOURCE, '/' + wifi_firmware.BLUETOOTH_RULE, 0o644)
    write('/etc/systemd/system/bluetooth.service.d/wc-identity.conf',
          '[Unit]\nRequires=wc-bluetooth-identity.service\nAfter=wc-bluetooth-identity.service\n')
    # The constrained publisher needs its writable parent on fresh /data.
    write('/usr/lib/tmpfiles.d/wc-integrations.conf', 'd /data/settings/integrations 0700 root root -\n')
    # Factory-only root. Existing Orb settings and identity live on /data and
    # the migration service preserves an already-running/enabled installation.
    chroot('systemctl', 'disable', 'orb.service', 'orb-update.timer')
    # Orb keeps its measurement data in RAM; see the file for why.
    put(REPO / 'userpatches/overlay/etc/default/orb', '/etc/default/orb', 0o644)
    # Grafana and Prometheus are the optional monitoring add-on (wc_monitoring):
    # a pinned bundle on DATA, mounted only while enabled. The image carries
    # only its pin, inert units, the CLI and an empty mount point.
    put(HERE / 'monitoring-addon.json', '/usr/share/wc-unified/monitoring-addon.json', 0o644)
    put(HERE / 'runtime/opt-wc-monitoring.mount', '/etc/systemd/system/opt-wc\\x2dmonitoring.mount', 0o644)
    put(HERE / 'runtime/wc-monitoring', '/usr/local/sbin/wc-monitoring')
    # The phones drive the add-on over SSH as the sensor login (status, relay
    # install of a file that must match the firmware pin, enable, disable).
    # ... read the update preflight, record drop choices, and run the console's
    # Tailscale actions (phone_sudoers).
    import phone_sudoers
    phone_sudoers.install(write)
    # The owner's changes travel through updates (wc_userlayer): record once per
    # dpkg run and once per boot; descriptions of earlier released bases let a
    # sensor that is still on one carry its changes into this image's successor.
    put(HERE / 'runtime/wc-userlayer', '/usr/local/sbin/wc-userlayer')
    put(HERE / 'runtime/wc-userlayer-record.service', '/etc/systemd/system/wc-userlayer-record.service', 0o644)
    chroot('systemctl', 'enable', 'wc-userlayer-record.service')
    # Accounts the owner creates stay below the image's ID range (image_accounts).
    import image_accounts
    image_accounts.install(root, chroot)
    for described in sorted((HERE / 'base-images').glob('*/*')):
        put(described, '/usr/share/wc-unified/base-images/' + described.parent.name + '/' + described.name, 0o644)
    (root / 'opt/wc-monitoring').mkdir(parents=True, exist_ok=True)
    put(HERE / 'runtime/wc_servers.py', '/usr/local/lib/wc-unified/wc_servers.py', 0o644)
    put(HERE / 'runtime/wc_reports.py', '/usr/local/lib/wc-unified/wc_reports.py', 0o644)
    put(HERE / 'runtime/wc_diagnostics.py', '/usr/local/lib/wc-unified/wc_diagnostics.py', 0o644)
    put(HERE / 'runtime/wc_spectrum.py', '/usr/local/lib/wc-unified/wc_spectrum.py', 0o644)
    put(HERE / 'runtime/wc_wcn7850_spectrum.py', '/usr/local/lib/wc-unified/wc_wcn7850_spectrum.py')
    put(HERE / 'runtime/wc_wcn7850_ftm.py', '/usr/local/lib/wc-unified/wc_wcn7850_ftm.py')
    link('/usr/local/sbin/wc-wcn7850-ftm', '/usr/local/lib/wc-unified/wc_wcn7850_ftm.py')
    put(HERE / 'runtime/wc_usb_spectrum.py', '/usr/local/lib/wc-unified/wc_usb_spectrum.py')
    link('/usr/local/sbin/wc-usb-spectrum', '/usr/local/lib/wc-unified/wc_usb_spectrum.py')
    link('/usr/local/sbin/wc-wcn7850-spectrum', '/usr/local/lib/wc-unified/wc_wcn7850_spectrum.py')
    for module in ('wc_radius_pki', 'wc_radius_profiles', 'wc_radius_settings', 'wc_radius_analysis', 'wc_radius_reports', 'wc_radius_jobs', 'wc_radius_routes'):
        put(HERE / 'runtime' / (module + '.py'), '/usr/local/lib/wc-unified/' + module + '.py', 0o644)
    put(HERE / 'runtime/wc_radius.py', '/usr/local/lib/wc-unified/wc_radius.py', 0o644)
    remove_withdrawn(root)
    cfree = HERE / 'vendor/cfreeradius-aarch64'
    pins = json.loads((HERE / 'inputs.json').read_text())['sources']
    if hashlib.sha256(cfree.read_bytes()).hexdigest() != pins['cfreeradius_aarch64_sha256']:
        raise ValueError('CfreeRADIUS ARM64 artifact SHA-256 mismatch')
    if cfree.read_bytes()[:4] != b'\x7fELF' or int.from_bytes(cfree.read_bytes()[18:20], 'little') != 183:
        raise ValueError('CfreeRADIUS artifact is not ARM64 ELF')
    put(cfree, '/usr/local/sbin/cfreeradius')
    put(REPO / 'LICENSE', '/usr/share/doc/wlan-commander-sensor/LICENSE', 0o644)
    put(HERE / 'vendor/cfreeradius-LICENSE', '/usr/share/doc/wc-cfreeradius/LICENSE', 0o644)
    write('/usr/share/doc/wc-cfreeradius/upstream-commit', pins['cfreeradius_commit'] + '\n')
    link('/etc/cfreeradius', '/data/settings/radius/cfreeradius')
    put(HERE / 'runtime/cfreeradius.service', '/etc/systemd/system/cfreeradius.service', 0o644)
    put(HERE / 'runtime/wc-radius-autostart.service', '/etc/systemd/system/wc-radius-autostart.service', 0o644)
    freeradius_config = root / 'etc/freeradius/3.0'
    freeradius_template = root / 'usr/share/wc-unified/defaults/freeradius'
    if freeradius_config.is_dir() and not freeradius_config.is_symlink():
        if freeradius_template.exists():
            raise ValueError('existing FreeRADIUS template needs inspection')
        freeradius_template.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(freeradius_config, freeradius_template)
    elif not freeradius_template.is_dir():
        raise ValueError('missing packaged FreeRADIUS configuration')
    link('/etc/freeradius/3.0', '/data/settings/radius/freeradius')
    put(HERE / 'runtime/wc-portal.service', '/etc/systemd/system/wc-portal.service', 0o644)
    put(HERE / 'runtime/wc-servers-autostart.service', '/etc/systemd/system/wc-servers-autostart.service', 0o644)
    put(HERE / 'runtime/wc-portal.nginx', '/etc/nginx/sites-available/wc-portal', 0o644)
    console_artifacts.install(root)
    for asset in (HERE / 'portal').rglob('*'):
        if asset.is_file() and not asset.is_relative_to(HERE / 'portal/console'):
            put(asset, '/usr/share/wc-portal/' + str(asset.relative_to(HERE / 'portal')), 0o644)
    default_site = root / 'etc/nginx/sites-enabled/default'
    default_site.unlink(missing_ok=True)
    link('/etc/nginx/sites-enabled/wc-portal', '/etc/nginx/sites-available/wc-portal')
    write('/etc/pam.d/wc-portal', 'auth required pam_unix.so\naccount required pam_unix.so\n')
    write('/etc/systemd/system/nginx.service.d/wc-portal.conf',
          '[Unit]\nRequires=wc-portal.service\nAfter=wc-portal.service\n')
    for suffix in ('path', 'service'):
        put(HERE / 'runtime' / ('wc-persist-login.' + suffix),
            '/etc/systemd/system/wc-persist-login.' + suffix, 0o644)
    vendor = REPO / 'vendor/wlanpiplus/source-codes/kali-arm/bsp'
    for name in ('wc-update', 'wc-go-device-info.sh'):
        put(vendor / 'scripts' / name, '/usr/local/sbin/' + name)
    for name in ('verify-artifact.sh', 'wc-install-deb.sh'):
        put(vendor / 'scripts' / name, '/usr/local/bin/' + name)
    put(HERE / 'runtime/wc-install-deb', '/usr/local/sbin/wc-install-deb')
    for source in (vendor / 'keys/trusted').glob('*.pub'):
        put(source, '/usr/share/wlan-commander/trusted-keys/' + source.name, 0o644)
    for name in ('wc-update', 'wc-update-confirm'):
        put(vendor / 'services/all' / (name + '.service'), '/etc/systemd/system/' + name + '.service', 0o644)
    defaults = (vendor / 'configs/wc-update.default').read_text()
    write('/etc/default/wc-update', defaults)
    write('/etc/wc-bootloader-abi', 'wc-ab-v2-2\n')
    write('/etc/default/cpufrequtils', overlay_files.CPUFREQUTILS)
    write('/etc/systemd/system/wc-cpu-limit-check.service.d/wc-board.conf',
          '[Unit]\nAfter=wc-board-setup.service\nRequires=wc-board-setup.service\nConditionPathExists=/run/wc-board/nanopi\n')
    write('/etc/wlan-commander-release', f'WC_PRODUCT=wlan-commander-sensor\nWC_VERSION={version}\nWC_CHANNEL={line}\nWC_LAYOUT=unified-ab-v2\nWC_BOOTLOADER_ABI=wc-ab-v2-2\nWC_KERNEL={contract.KERNEL}\n')
    write('/etc/wlanpi-release', f'VERSION={version}\nPRODUCT=WLAN Commander\n')
    write('/etc/fstab', 'proc /proc proc defaults 0 0\ntmpfs /tmp tmpfs defaults,nosuid 0 0\n')
    (root / 'boot/firmware').mkdir(parents=True, exist_ok=True)
    (root / 'data').mkdir(exist_ok=True)
    seed = root / 'usr/share/wc-unified/home'
    home = root / 'home/wlanpi'
    if not home.is_symlink():
        if seed.exists():
            raise ValueError('home seed already exists; inspect partial installation')
        seed.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(home, seed)
        # Never ship image-builder credentials or shell history.
        for name in ('.ssh', '.bash_history', '.zsh_history'):
            path = seed / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        home.symlink_to('/data/home/wlanpi')
    link('/etc/wlanpi-profiler/config.ini', '/data/settings/profiler.ini')
    reports = root / 'var/www/html/profiler'
    if reports.is_dir() and not reports.is_symlink():
        reports.rmdir()  # Refuse to replace a nonempty offline report directory.
    link('/var/www/html/profiler', '/data/tools/profiler/reports')
    link('/etc/machine-id', '/data/identity/machine-id')
    link('/var/lib/dbus/machine-id', '/etc/machine-id')
    bluetooth = root / 'var/lib/bluetooth'
    if bluetooth.is_dir() and not bluetooth.is_symlink():
        if list(bluetooth.iterdir()):
            raise ValueError('offline root contains Bluetooth pairing identities')
        bluetooth.rmdir()
    link('/var/lib/bluetooth', '/data/settings/bluetooth')
    # systemd StateDirectory refuses this persistent-state symlink. The
    # initramfs creates the target before services start; permit BlueZ to use it.
    write('/etc/systemd/system/bluetooth.service.d/wc-persistence.conf',
          '[Unit]\nRequiresMountsFor=/data/settings/bluetooth\n'
          '[Service]\nStateDirectory=\nReadWritePaths=/data/settings/bluetooth\n')
    for key in (root / 'etc/ssh').glob('ssh_host_*'):
        key.unlink()
    write('/etc/ssh/sshd_config.d/10-wc-identity.conf', ''.join(
        'HostKey /data/identity/ssh/ssh_host_' + kind + '_key\n' for kind in ('ed25519', 'rsa', 'ecdsa')))
    for name in ('ssh', 'avahi-daemon', 'wc-monitor-boot', 'wc-update', 'wc-update-confirm', 'wlanpi-core'):
        identity = name in ('ssh', 'avahi-daemon', 'wlanpi-core')
        write('/etc/systemd/system/' + name + '.service.d/wc-board.conf',
              '[Unit]\nRequires=wc-board-setup.service' +
              (' wc-identity-setup.service' if identity else '') + '\nAfter=wc-board-setup.service' +
              (' wc-identity-setup.service' if identity else '') + '\n')
    overlay = REPO / 'userpatches/overlay'
    for name in ('wc-thermal', 'usb-gadget', 'wc-power-profile'):
        put(overlay / 'usr/local/sbin' / name, '/usr/local/sbin/' + name)
    write('/usr/local/sbin/wc-monitor', monitor, 0o755)
    for name in ('wc-monitor-boot', 'wc-thermal', 'usb-gadget-rebind', 'wc-power-early', 'wc-power-profile'):
        put(overlay / 'etc/systemd/system' / (name + '.service'), '/etc/systemd/system/' + name + '.service', 0o644)
    # Do not unbind the gadget on shutdown: on the bus-powered Go the host can
    # remove USB power before the CM4 completes its reboot. The kernel tears the
    # gadget down at reset; explicit maintenance can call usb-gadget stop.
    write('/etc/systemd/system/usb-gadget.service',
          '[Unit]\nDescription=WLAN Commander USB Ethernet\nAfter=local-fs.target wc-board-setup.service\nRequires=wc-board-setup.service\n'
          '[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/usr/local/sbin/usb-gadget start\n'
          '[Install]\nWantedBy=multi-user.target\n')
    # Without a Bluetooth radio these two fail at every start: wait longer after each failure, up to ten minutes.
    # Here, not where their units are written (build-common-tools.sh): a release starts from the finished root of
    # the one before it, which does not run that again.
    for name in ('bt-agent', 'bt-network'):
        write('/etc/systemd/system/' + name + '.service.d/wc-restart.conf',
              '[Service]\nRestartSteps=8\nRestartMaxDelaySec=10min\n')
    # Two records of the base system name folders of the machine that built it. The file names are enough.
    for record in ('usr/share/wc-unified/provenance/rootfs-seed.sha256',
                   *(str(path.relative_to(root)) for path in root.glob('usr/lib/linux-u-boot-*/u-boot-metadata*.sh'))):
        path = root / record
        if path.is_file() and not path.is_symlink():
            path.write_text(re.sub(r'/(?:home|Users)/(?:[\w.-]+/)+', '', path.read_text()))
    # A hook of old images. It lost the one-time start flag of the Pi firmware.
    (root / 'usr/lib/systemd/system-shutdown/50-wc-go-safe-reboot').unlink(missing_ok=True)
    write('/etc/systemd/system/wc-thermal.service.d/wc-board.conf',
          '[Unit]\nAfter=wc-board-setup.service\nRequires=wc-board-setup.service\n')
    put(overlay / 'etc/default/wc-thermal', '/etc/default/wc-thermal', 0o644)
    put(overlay / 'etc/udev/rules.d/90-usb-gadget-udc.rules', '/etc/udev/rules.d/90-usb-gadget-udc.rules', 0o644)
    put(overlay / 'etc/udev/rules.d/90-wc-monitor.rules', '/etc/udev/rules.d/90-wc-monitor.rules', 0o644)
    put(overlay / 'etc/ssh/sshd_config.d/20-wc-clientalive.conf', '/etc/ssh/sshd_config.d/20-wc-clientalive.conf', 0o644)
    for name in ('etc/ssh/sshd_config.d/30-wc-login.conf', 'etc/systemd/resolved.conf.d/10-wc-names.conf'):
        put(overlay / name, '/' + name, 0o644)
    put(overlay / 'etc/sysctl.d/60-wc-dead-peer.conf', '/etc/sysctl.d/60-wc-dead-peer.conf', 0o644)
    # A computer on the Cubie A7Z's USB-C 3 port takes the host role by a PD Data Role Swap,
    # and the gadget follows it onto that port's dwc3. Inert on boards without a DRD Type-C port.
    put(overlay / 'usr/local/sbin/wc-typec-device-role', '/usr/local/sbin/wc-typec-device-role')
    put(overlay / 'etc/systemd/system/wc-typec-device-role@.service',
        '/etc/systemd/system/wc-typec-device-role@.service', 0o644)
    put(overlay / 'etc/udev/rules.d/91-wc-typec-device-role.rules',
        '/etc/udev/rules.d/91-wc-typec-device-role.rules', 0o644)
    # What a board's 40-pin header can do beyond GPIO (header_overlays.py builds the functions).
    put(HERE / 'runtime/wc-header', '/usr/local/sbin/wc-header')
    put(HERE / 'runtime/wc-header.service', '/etc/systemd/system/wc-header.service', 0o644)
    put(HERE / 'runtime/60-wc-header.rules', '/etc/udev/rules.d/60-wc-header.rules', 0o644)
    # Only networkd owns Ethernet and USB. Capture radios are left unmanaged.
    for directory in ('etc/netplan', 'etc/systemd/network'):
        for path in (root / directory).glob('*'):
            if path.is_file() or path.is_symlink():
                path.unlink()
    for name in ('10-ethernet.network', '20-usb0.network'):
        put(overlay / 'etc/systemd/network' / name, '/etc/systemd/network/' + name, 0o644)
    # Link-local addresses cannot seed networkd's DHCP server.
    for name in ('30-pan0.netdev', '30-pan0.network'):
        put(HERE / 'runtime' / name, '/etc/systemd/network/' + name, 0o644)
    write('/etc/systemd/network/10-wc-a7z-management.link', A7Z_MANAGEMENT_LINK)
    write('/etc/systemd/network/25-wc-a7z-management.network', A7Z_MANAGEMENT_NETWORK)
    write('/etc/systemd/network/10-wc-a7s-management.link', A7S_MANAGEMENT_LINK)
    write('/etc/systemd/network/25-wc-a7s-management.network', A7S_MANAGEMENT_NETWORK)
    write('/etc/network/interfaces', 'auto lo\niface lo inet loopback\n')
    link('/etc/resolv.conf', '/run/systemd/resolve/stub-resolv.conf')
    for name in ('NetworkManager', 'networking', 'dhcpcd', 'wpa_supplicant', 'armbian-resize-filesystem',
                 'armbian-hardware-optimize', 'armbian-hardware-monitor',
                 'armbian-firstrun', 'armbian-firstlogin', 'rpi-resizerootfs', 'wc-hostname', 'wc-storage-check',
                 'systemd-firstboot', 'systemd-networkd-wait-online'):
        local = root / ('etc/systemd/system/' + name + '.service')
        if local.is_file() and not local.is_symlink():
            backup = root / ('usr/share/wc-unified/disabled-services/' + name + '.service')
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(local, backup)
        chroot('systemctl', 'mask', name + '.service')
    # The base image masks atftpd.service and leaves its socket on, which then fails at every start.
    if (root / 'etc/systemd/system/atftpd.service').is_symlink() and (root / 'usr/lib/systemd/system/atftpd.socket').is_file():
        chroot('systemctl', 'disable', 'atftpd.socket')
    # The base image enables this instance even on boards without ttyS0, which delays
    # multi-user.target (and update confirmation) by 90 seconds. Leave the template
    # unmasked: systemd-getty-generator selects the real consoles at boot.
    chroot('systemctl', 'disable', 'serial-getty@ttyS0.service')
    # Armbian signs in as root on every console until armbian-firstlogin, masked above, has run.
    import console_login
    console_login.install(root)
    for name in ('wc-board-setup', 'wc-identity-setup', 'wc-portal', 'wc-servers-autostart', 'wc-radius-autostart', 'nginx', 'wc-settings', 'wc-tools', 'wc-modes', 'wc-update', 'wc-update-confirm', 'wc-monitor-boot', 'wc-radio-readiness', 'wc-thermal', 'wlanpi-networkinfo',
                 'usb-gadget', 'systemd-networkd', 'systemd-resolved', 'avahi-daemon', 'ssh', 'wlanpi-core', 'wlanpi-fpms', 'wc-grow-data',
                 'wc-prepare-slot', 'wc-trial-guard', *(['wc-crash-log'] if wc_parts.CRASH_LOG else []), 'wc-first-config',
                 # Cubie A7Z and NanoPi USB power budget; both exit at once on every other board.
                 'wc-power-early', 'wc-power-profile',
                 # Skipped until an owner turns a header function on.
                 'wc-header'):
        chroot('systemctl', 'enable', name + '.service')
    chroot('systemctl', 'enable', 'wc-persist-login.path')
    # Avoid an early sysinit dependency left by the base image's gadget unit.
    (root / 'etc/systemd/system/sysinit.target.wants/usb-gadget.service').unlink(missing_ok=True)
    for service in (root / 'etc/avahi/services').glob('*.service'):
        service.unlink()
    write('/etc/avahi/services/wlan-commander.service',
          '<?xml version="1.0"?><!DOCTYPE service-group SYSTEM "avahi-service.dtd">\n'
          '<service-group><name replace-wildcards="yes">%h</name>' + ''.join(
              '<service><type>' + kind + '</type><port>22</port><txt-record>image=wlan-commander-sensor</txt-record>'
              f'<txt-record>ver={version}</txt-record><txt-record>layout=unified-ab-v2</txt-record></service>'
              for kind in ('_wlanpi._tcp', '_ssh._tcp')) + '</service-group>\n')
    write('/etc/modprobe.d/wc-nexmon.conf', 'options brcmfmac nexmon=1\n')
    # The root keeps the builders' deny-all /usr/sbin/policy-rc.d, which offline
    # builds check for. A booted sensor bind-mounts
    # this policy over it: maintainer scripts may restart running services
    # after an upgrade, never start others.
    if (root / 'usr/sbin/policy-rc.d').read_text().strip() != '#!/bin/sh\nexit 101':
        raise ValueError('Offline package service-start guard required')
    put(HERE / 'runtime/policy-rc.d', '/usr/local/lib/wc-unified/policy-rc.d')
    put(HERE / 'runtime/usr-sbin-policy-rc.d.mount', '/etc/systemd/system/usr-sbin-policy\\x2drc.d.mount', 0o644)
    chroot('systemctl', 'enable', 'usr-sbin-policy\\x2drc.d.mount')
    subprocess.run(['python3', str(HERE / 'adapt-core.py'), str(root)], check=True)
    import build_folders
    build_folders.clean(root)
    # Last of what changes files: nothing secret may be in the image, or readable by the wrong account.
    import image_secrets
    image_secrets.install(root)
    # Without bytecode in the image, the first import of each module after every
    # image update writes __pycache__ onto the root.
    # Precompile with the interpreter the services run.
    chroot('/opt/wlanpi-core/bin/python', '-m', 'compileall', '-q', '/usr/local/lib/wc-unified')
    chroot('/usr/bin/python3', '-m', 'compileall', '-q', '/' + qualcomm_sdr.LIB)
    page = panel_line.install(root)
    if page:
        chroot('/opt/wlanpi-fpms/bin/python', '-m', 'compileall', '-q', page)
    subprocess.run(['python3', str(HERE / 'qa/verify-panel-startup.py'), str(root)], check=True)
    overlay_files.validate(root, monitor)
    print('Installed shared runtime; kernel, firmware, API and initramfs assembly remain separate gates.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--version', default='2.0.0')
    # No default: a stable image that calls itself beta offers betas to people who never chose them.
    parser.add_argument('--line', choices=release_metadata.LINES, required=True, help='which updates its sensors get: stable versions, or the betas')
    parser.add_argument(
        '--kit-stage',
        type=Path,
        default=None,
        help='MediaTek SDR kit stage dir from scripts/build-mediatek-sdr-kit.sh (or set WLC_MEDIATEK_KIT_STAGE)',
    )
    parser.add_argument('--qualcomm-stage', type=Path, help='output of qualcomm_sdr.py build (or set WLC_QUALCOMM_KIT_STAGE)')
    args = parser.parse_args()
    install(args.root, args.version, kit_stage=args.kit_stage, qualcomm_stage=args.qualcomm_stage, line=args.line)

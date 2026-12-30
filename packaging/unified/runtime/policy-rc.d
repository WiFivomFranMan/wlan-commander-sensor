#!/bin/sh
# Service policy for Debian maintainer scripts (invoke-rc.d, deb-systemd-invoke).
#
# A package operation may stop, restart or reload a service that is running,
# and may start one again only if this policy saw it running when a maintainer
# script stopped it. It never starts anything that was not already running:
# Commander starts its optional daemons itself, under resource leases.
# Offline image builds (no booted systemd) deny every action: exit 101.
# Live state only: the stop records are in /run and vanish at reboot.
unit=
actions=
for argument in "$@"; do
    case $argument in
        --*) ;;
        *) if [ -z "$unit" ]; then unit=$argument; elif [ -z "$actions" ]; then actions=$argument; fi ;;
    esac
done
[ -d /run/systemd/system ] || exit 101
[ -n "$unit" ] && [ -n "$actions" ] || exit 101
case $unit in
    */*|.*) exit 101 ;;
    *.service|*.socket|*.timer|*.path) ;;
    *) unit=$unit.service ;;
esac
records=/run/wc-policy-rc
active() { systemctl is-active --quiet "$unit"; }
for action in $actions; do
    case $action in
        stop|force-stop)
            if active; then mkdir -p -m 0700 "$records" && : >"$records/$unit"; fi ;;
        start)
            [ -e "$records/$unit" ] || exit 101
            rm -f "$records/$unit" ;;
        restart|reload-or-restart)
            # Starts an inactive unit, so only one this policy saw running.
            active || [ -e "$records/$unit" ] || exit 101
            rm -f "$records/$unit" ;;
        reload|force-reload|try-restart|try-reload-or-restart)
            active || exit 101 ;;
        status) ;;
        *) exit 101 ;;
    esac
done
exit 0

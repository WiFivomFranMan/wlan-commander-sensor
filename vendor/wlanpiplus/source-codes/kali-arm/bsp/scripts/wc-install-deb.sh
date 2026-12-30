#!/bin/bash
#
# Install a package when nobody is there to answer questions.
#
# `dpkg -i` alone asks when a file in /etc differs from the package's. Without a terminal it then stops half
# way, and the package stays unconfigured. --force-confold keeps the owner's file instead.
#
# wc-update and the phone apps call this, never dpkg itself.
set -euo pipefail

DEB="${1:-}"
[ -n "$DEB" ] || { echo "usage: $0 <package.deb>" >&2; exit 2; }
[ -f "$DEB" ] || { echo "ERROR: no such file: $DEB" >&2; exit 2; }

[ "$(id -u)" = 0 ] || { echo "ERROR: must run as root" >&2; exit 2; }

export DEBIAN_FRONTEND=noninteractive

dpkg -i \
    --force-confdef \
    --force-confold \
    "$DEB" </dev/null

# dpkg -i can exit 0 having left the package unconfigured, so assert the state
# rather than trusting the exit code.
PKG="$(dpkg-deb -f "$DEB" Package)"
WANT="$(dpkg-deb -f "$DEB" Version)"
STATUS="$(dpkg-query -W -f='${Status}' "$PKG" 2>/dev/null || echo "not-installed")"
HAVE="$(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null || echo "-")"

if [ "$STATUS" != "install ok installed" ]; then
    echo "ERROR: $PKG is '$STATUS' after install, expected 'install ok installed'" >&2
    exit 1
fi
if [ "$HAVE" != "$WANT" ]; then
    echo "ERROR: $PKG is version $HAVE after install, expected $WANT" >&2
    exit 1
fi

echo "OK: $PKG $HAVE installed and configured"

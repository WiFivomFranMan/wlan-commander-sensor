#!/bin/bash
#
# All tests of wc-update that need no sensor. They can't show that a board really starts the other system
# half, or that a card really holds what was written.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"

echo "[1/3] python syntax"
python3 -m py_compile "$REPO/source-codes/kali-arm/bsp/scripts/wc-update"
echo "  ok"

echo "[2/3] systemd unit syntax"
for unit in wc-update.service wc-update-confirm.service; do
    path="$REPO/source-codes/kali-arm/bsp/services/all/$unit"
    # A Mac has no systemd-analyze. Then only look for the sections: systemd ignores a line in the wrong one
    # without a word.
    if command -v systemd-analyze >/dev/null 2>&1; then
        systemd-analyze verify "$path" || exit 1
    else
        grep -q '^\[Unit\]'    "$path" || { echo "  $unit: no [Unit]"; exit 1; }
        grep -q '^\[Service\]' "$path" || { echo "  $unit: no [Service]"; exit 1; }
        grep -q '^\[Install\]' "$path" || { echo "  $unit: no [Install]"; exit 1; }
    fi
    echo "  $unit ok"
done

echo "[3/3] unit tests"
exec python3 "$HERE/test_wc_update.py" "$@"

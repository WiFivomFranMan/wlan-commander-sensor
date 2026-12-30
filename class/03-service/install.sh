#!/bin/sh
# Run on the sensor:  sudo sh ~/mytool/install.sh          start the page now and at every start
#                     sudo sh ~/mytool/install.sh remove   take it away again (your files stay)
set -eu
[ "$(id -u)" = 0 ] || { echo "Run it with sudo." >&2; exit 1; }
unit=/etc/systemd/system/mytool.service
if [ "${1:-}" = remove ]; then
    systemctl disable --now mytool.service 2>/dev/null || true
    rm -f "$unit"
    systemctl daemon-reload
    echo "Removed. Your files are still in /home/wlanpi/mytool."
    exit 0
fi
here=$(cd "$(dirname "$0")" && pwd)
for file in page.py mytool.py clinic.pcap mytool.service; do
    [ -f "$here/$file" ] || { echo "Missing: $here/$file" >&2; exit 1; }
done
[ "$here" = /home/wlanpi/mytool ] || [ "$here" = /data/home/wlanpi/mytool ] || { echo "Put the files in /home/wlanpi/mytool first." >&2; exit 1; }
install -m 644 "$here/mytool.service" "$unit"
systemctl daemon-reload
systemctl enable mytool.service
systemctl restart mytool.service
sleep 2
systemctl is-active --quiet mytool.service || { journalctl -u mytool.service -n 15 --no-pager; exit 1; }
echo "Running. Open http://198.18.42.1:8088/ on the laptop that has the USB cable."

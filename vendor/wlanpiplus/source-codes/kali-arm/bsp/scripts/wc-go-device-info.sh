#!/bin/bash
#
# Read what a WLAN Pi Go says about itself. Its microcontroller sends one line per second on /dev/ttyAMA0:
#
#   product,version,candidate,hardware,error,tested,rfuA,rfuB,
#   timeSinceStart,usbVoltage,rfuC,vBatt,serial
#
# Product 14 is the Go. The values go to /home/.device-info/, where other WLAN Pi programs look for them.
#
# Derived from go-hw-machine-id.sh and go-serial2json.sh in WLAN-Pi/pi-gen-bookworm (author Josh Schmelzle,
# BSD-3; see packaging/ab/LICENSE.wlanpi). Unlike those it does not change /etc/machine-id and does not lock
# its files.

set -u

SERIAL_DEVICE="/dev/ttyAMA0"
DEVICE_INFO_DIR="/home/.device-info"
TIMEOUT=3
MAX_ATTEMPTS=5
RETRY_DELAY=2

log() { echo "wc-go-device-info: $1"; }

if [ "$(id -u)" -ne 0 ]; then
    log "ERROR: must run as root"
    exit 1
fi

if [ ! -c "$SERIAL_DEVICE" ]; then
    log "no $SERIAL_DEVICE - not a Go, or the uart overlays are missing from config.txt"
    exit 0
fi

line=""
attempt=1
while [ "$attempt" -le "$MAX_ATTEMPTS" ]; do
    if ! stty -F "$SERIAL_DEVICE" 115200 -icrnl -ixon -ixoff -opost -isig -icanon -echo 2>/dev/null; then
        log "attempt $attempt: could not configure $SERIAL_DEVICE"
    else
        line=$(timeout "$TIMEOUT" grep -m1 -E '^[0-9]+,' "$SERIAL_DEVICE" 2>/dev/null || true)
        [ -n "$line" ] && break
        log "attempt $attempt: no data within ${TIMEOUT}s"
    fi
    attempt=$((attempt + 1))
    [ "$attempt" -le "$MAX_ATTEMPTS" ] && sleep "$RETRY_DELAY"
done

if [ -z "$line" ]; then
    log "ERROR: no identity line from $SERIAL_DEVICE after $MAX_ATTEMPTS attempts"
    exit 1
fi

IFS=',' read -r product version candidate hardware error tested \
    rfuA rfuB timeSinceStart usbVoltage rfuC vBatt serial <<< "$line"

serial=$(echo "${serial:-}" | tr -d '\r\n')
product=$(echo "${product:-}" | tr -d '\r\n')

if [ -z "$product" ]; then
    log "ERROR: could not parse a product id out of: $line"
    exit 1
fi

mkdir -p "$DEVICE_INFO_DIR"
chmod 755 "$DEVICE_INFO_DIR"

printf '%s' "$serial" | base64 > "$DEVICE_INFO_DIR/serial"
printf '%s' "$product" > "$DEVICE_INFO_DIR/productid"
printf '%s' "${candidate:-}" > "$DEVICE_INFO_DIR/firmware"
printf '%s' "${hardware:-}" > "$DEVICE_INFO_DIR/revision"
chmod 644 "$DEVICE_INFO_DIR"/serial "$DEVICE_INFO_DIR"/productid \
          "$DEVICE_INFO_DIR"/firmware "$DEVICE_INFO_DIR"/revision

# "Go" is the exact word other WLAN Pi programs look for.
if [ "$product" = "14" ]; then
    echo "Go" > "$DEVICE_INFO_DIR/model"
    chmod 644 "$DEVICE_INFO_DIR/model"
    log "identified as WLAN Pi Go (product=14, serial=$serial, fw=${candidate:-?}, rev=${hardware:-?})"
else
    log "MCU present but product=$product is not a Go (14); leaving model unset"
fi

exit 0

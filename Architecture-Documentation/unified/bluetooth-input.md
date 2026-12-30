# Bluetooth keyboards and mice
**Device → Bluetooth** in the web page or on the touch screen: put the keyboard or mouse in pairing mode, scan, choose it, follow the question. A keyboard
may ask you to type a code and press Enter. Saved devices have Reconnect, Disconnect and Forget. Phones are not listed here and are not touched.
A keyboard with a USB receiver needs none of this.

## Who may pair
- Only the owner's browser, never an API key or the phone app. The browser that starts a scan has two minutes, and only it sees the codes.
- Closing the page, signing out or changing the password ends the pairing. If the browser is silent for twenty seconds, it ends too.
- The sensor is never visible for others. It accepts only the device you chose. A device without a code needs your yes.
- A new device is trusted only when it really is a keyboard or mouse. Otherwise the pairing is taken back.
- Codes are never written down or logged. The pairing itself is kept in `/data/settings/bluetooth` and survives updates.

**Input ready** means more than a connection: the pairing is saved and Linux sees the keyboard or mouse.

## How it is built
A service of its own talks to BlueZ (5.82, its Agent1, Device1 and Adapter1 interfaces); the web server reaches it over a socket that only root can
open. A slow pairing therefore never holds up the web page. BlueZ needs a "default agent" to pair older keyboards: the service takes that place only while
it pairs, then gives it back.

`wc-bluetooth.service` and `wc-bluetooth-identity.service` start only when there is a Bluetooth radio and `/data/settings/bluetooth-disabled` doesn't exist. So
a board without Bluetooth, such as the NanoPi Zero2, stays quiet.

## Boards
- **On by default:** Raspberry Pi 4, Compute Module 4 and 5, Raspberry Pi 5, WLAN Pi Pro. They use the firmware `BCM4345C0` from
  [Raspberry Pi's package](https://github.com/RPi-Distro/bluez-firmware), under the name each board looks for.
- **To switch it off:** the image builder's `--disable-onboard-bluetooth`.
- **The same address twice:** these chips can start with the maker's example address, the same on every board. Before BlueZ starts, `wc-bluetooth-identity` gives
  such a chip an address of its own, made from the sensor's identity. Real addresses, USB adapters and other boards are left alone. If devices are already saved under
  the example address, it changes nothing, because they would be lost.

Tests: `tests/unified-bluetooth.py`, `tests/test_bluetooth_restart.py`. They can't show that a certain keyboard types: try yours.

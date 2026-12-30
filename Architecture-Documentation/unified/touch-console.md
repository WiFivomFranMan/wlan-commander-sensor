# A small touch screen on a Raspberry Pi 5
Supported is one panel: CUQI/MHS35, 480×320, SPI, with an ADS7846 touch controller. The owner turns it on in **Device → Touch display**,
chooses the standard or the 180° position, and restarts. Don't use this setting for another panel. Nothing is probed on other boards.

## On the screen
- Six tiles: Wi-Fi, Capture, Network tests, Services, Results, Device. **Full Console** opens the pages of the web console.
- A bar with Home, Back, Up, Down, Keys and Lock is always there, also on the pages of other tools.
- The keyboard opens for text fields; Done and Cancel are above it. Tap the number key twice to keep the numbers. A USB keyboard works too.
- Drag the page, or use Up and Down.
- The browser speed test is hidden: on the sensor itself it would only measure the sensor. Use an iPerf3 or xfr server instead.

## Settings
The profile, the position, 30 or 60 Hz (experimental) and the calibration are kept in `/data`, for this board's serial number. They survive
updates. The calibration takes four corners and checks itself with a fifth point; **Recalibrate** starts it at the next start.
The refresh rate is what the driver is asked for, not a measured frame rate.

## Security
- Only the display preparation and Xorg run as root. Chromium, Openbox and the keyboard run as `wc-panel`, an account without a login.
- Chromium's sandbox and the HTTPS check stay on. The account trusts only this sensor's own certificate.
- The browser is controlled through a private pipe. There is no debugging port.
- It opens only this sensor's pages. Other links lead back to Home.
- The panel has no rights of its own: the owner signs in as everywhere else.
- Lock, or five minutes without a touch, signs out and throws the browser's data away. Requests in the background don't count as a touch.
- If the API is gone, the session closes and the lock screen waits for it.

An update is kept only when an enabled panel comes back on the new version. The parts: `wc_display*.py`, `wc_kiosk*.py`,
`wc_panel_*.py`, `wc_touch_calibration.py`, and `packaging/unified/kiosk/`. Tests: `tests/unified-touch-display.py`.

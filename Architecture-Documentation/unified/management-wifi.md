# Choosing the sensor's own Wi-Fi network
**Not switched on in 27.1.0** (`WIFI_PAGE` in `runtime/wc_parts.py`): it waits for its test on a real board. Until then `wc-wifi.txt` on the card is the way.

A sensor without Ethernet (Radxa Cubie A7Z; the A7S has both) is managed over its onboard radio. Until 2.1.62 the only
way to choose its network was `wc-wifi.txt` on the card. This adds **Device → Wi-Fi connection**
(`#/connection`): the current network, the networks in range, join, and forget.

| | |
|---|---|
| Joining, the saved network, the card file | `runtime/wc_management.py`, `wc-management-wifi.service` |
| The page's API and the change itself | `runtime/wc_wifi.py`, `wc-wifi-change.service` |
| The page | `console/src/wifi.tsx`, its sentences in `wifi-text.ts` |
| Saved network | `/data/settings/management-wifi.conf`, 0600 |
| While a change runs | `/run/wc-management-wifi/`, 0700: `active.conf` (a link), `trial.conf`, `change.json` (no secret) |

**Only the management radio is touched**, on the boards in `wc_management.DRIVERS`. A board without one is told that it
is managed over a cable, and no command runs. So no capture radio is ever raised or scanned here: not a BE200 beside its
monitor, and not a card in spectrum mode.

## A change is a trial

The owner usually sits on the connection being changed. So the sensor never believes that a network is good because it
could join it: it waits until somebody reaches it there.

1. **Join** checks the name and password, reserves the radio in the resource registry (an update or other maintenance
   refuses it), writes the network to `/run` and starts `wc-wifi-change.service`. Nothing under `/data` changes.
2. After 3 s, so that the browser gets its answer, `active.conf` points to the new network and `wpa_supplicant` reads its
   file again. It gets 45 s to join and 30 s for an address. An address from before the change does not count: networkd is
   told to start over, and the lease must be a new one.
3. The sensor waits **5 minutes** for a signed-in browser to say `keep`. The page says it by itself on any of its pages,
   once, when it has reached the sensor after the change.
4. `keep` writes the network to `/data/settings` and syncs it. Only then is the old one gone.

| What goes wrong | What brings the old network back |
|---|---|
| Wrong password, not found, refused, no address, network gone again for 45 s, nobody comes, "Go back now" | the service |
| The service crashes or is killed | its `ExecStopPost`, `wc_wifi.py restore` |
| The radio's driver hangs in that cleanup, or the cleanup is killed | the saved network is chosen before anything that can hang; the page reads a change without a running service as over, so the next one is not refused |
| `wpa_supplicant` crashes | nothing has to: systemd starts it again and the trial goes on |
| The console restarts, or the session ends | nothing has to: sign in again, and the page keeps the network |
| Power cut or restart | `/run` is empty, so the sensor starts with the saved network |

**A browser on a cable proves nothing about the Wi-Fi.** It reaches the sensor whatever happens there. It keeps the network
by itself only when the change was made from a cable too. If the owner started the change over Wi-Fi, a page on
a cable, or on the sensor's screen, asks instead. It also asks when the network has a sign-in page.

**A network with a sign-in page** is recognised by the address service (RFC 8910) or by a request to
`http://wlancommander.com/`, the host the update check uses anyway, that is answered by something else. The request goes out
through this radio only. The sensor cannot sign in there, and the page says so. No Internet at all is said too, and is no fault.

**Forget** is refused to a browser that came over the Wi-Fi network: it would cut itself off.

## Networks

- WPA2, WPA3, both, open, and open with encryption (OWE). Hidden networks by name. WPA2 comes first where a network offers both.
- Enterprise and WEP networks are listed and named as not supported.
- A name is any 1 to 32 bytes. The list hands out the bytes (`id`, hex), so a name that is no text can be joined too. Signs
  that are not printable are replaced before they are shown.
- A password has 8 to 63 bytes. A double quote is refused, here and in the card file.
- The list holds what this radio receives. The Cubie's radio has 2.4 and 5 GHz. It follows the
  owner's country, or the image's own default (US); the page names it, because a network on a channel that is not allowed
  there does not appear.

## API

Owner's browser session only, no phone token and no API key (`tests/test_api_access.py`). A sensor that has not been set up refuses all of it.

| | |
|---|---|
| `GET /device/wifi` | state, ways in, the change under way or the last one since the start |
| `POST /device/wifi/scan` | networks in range |
| `POST /device/wifi/join` | `{network: id}` or `{name}`, and `password` |
| `POST /device/wifi/keep`, `/back` | `{change: id}` |
| `DELETE /device/wifi/network` | forget |

No answer, log line, command line or file outside those two folders holds the password.

## Tests

`tests/test_wifi_page.py`, `tests/unified-management.py`, `packaging/unified/console/tests/wifi.test.mjs`. It was also tried against eight simulated
networks in a virtual sensor. A real radio of a Cubie has its own ways and was not tried yet.

## Still to be tried on a Cubie

The simulated radio is not the AIC8800, whose driver has its own ways. About 15 minutes, with the USB cable connected all the time:

1. Start with no saved network. The list has to fill: before 2.1.63 nothing ran on this radio without a saved network.
2. Join a WPA2 network from the cable. Restart. The sensor is back on it.
3. From a phone on that network, join a second one, move the phone, open the `.local` address and sign in. The notice says that the network is kept.
4. Once more with a wrong password. Note how long it takes until the phone reaches the sensor again. In the simulation: noticed after 25 to 30 s.
5. Pull the power while the page says "Joining". The old network is back after the start.
6. A WPA3-only network. If the radio cannot do it, the sensor has to go back by itself.
7. Look for networks while a capture runs on the capture card. The capture goes on without a gap.

# Licences, and what is not here
| Part | Licence |
|---|---|
| Everything not named below | MIT, [LICENSE](LICENSE) |
| `hardware/nanopi-zero2-magsafe-case/` (printed case) | CC BY 4.0, [LICENSE](hardware/nanopi-zero2-magsafe-case/LICENSE) |
| `vendor/wlanpiplus/source-codes/kali-arm/`, except the file below (updater) | GPL-2.0, [LICENSE](vendor/wlanpiplus/source-codes/kali-arm/LICENSE) |
| `vendor/wlanpiplus/source-codes/kali-arm/bsp/scripts/wc-go-device-info.sh` | BSD-3-Clause, WLAN Pi, [LICENSE.wlanpi](vendor/wlanpiplus/packaging/ab/LICENSE.wlanpi) |
| `packaging/unified/portal/console/` | MIT, with React, React DOM and Scheduler (MIT, Facebook) inside: [THIRD-PARTY-NOTICES.txt](packaging/unified/portal/console/THIRD-PARTY-NOTICES.txt) |
| `userpatches/overlay/usr/share/keyrings/orbforge-keyring.gpg` | Orb's public key, only to check Orb's packages |
| Names and logos (WLAN Commander, `wc-logo.png`, names of other makers) | not licensed. Give your own version another name |

This project began from the NanoPi Zero2 sensor image by Intuitibits (MIT, Copyright (c) 2026 Intuitibits).

The Wi-Fi profiles for RADIUS (`wc_radius_profiles.py`) follow an earlier program by the same author, RADIUS-Compliance.

Thanks to the [WLAN Pi community](https://github.com/WLAN-Pi), Kali Linux, Armbian, Debian and Wireshark. None of them endorses this project.

## Not in this repository
| What | Why | Where instead |
|---|---|---|
| Linux kernel changes, U-Boot, image builder, signing tools | need a build computer and hours | source archive of each [release](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases) |
| Finished programs (firmware for ESP32 boards, Wi-Fi drivers, spectrum tools, RADIUS servers) | large, each with its own licence | release source archive, or their makers |
| The program that checks RADIUS recordings: `radcheck` 1.0.0-rc6 from the WBA's public repository `radius-requirements`, commit `f3634608`, inside a worker of ours. Some of its accounting tests, and two recordings they use, come from the WBA's public `radius-accounting-testbed` (GPL-2.0) | finished file for the sensor, GPL-2.0-or-later. The WBA does not endorse this project | full source and licence in the release source archive, `packaging/unified/radius-worker/` |
| Descriptions of older images | 16 MB, only for updates | release source archive |
| `wc_c5_rf.py`, `wc_c5_worker.py` | control a radio transmitter that belongs in a shielded box. A placeholder keeps the API and its tests running. What guards the transmitter is here (`wc_rf_approval.py`, `wc_c5.py`), and so is its page; without the missing files they can't start a transmission | not public here |
| `wc_wcn7850_ftm.py` | uses a card maker's undocumented test interface | not public here |
| `wc_slate_radio.py` and access point ports | another product, unfinished | – |

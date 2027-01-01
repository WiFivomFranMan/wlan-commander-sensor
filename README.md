# WLAN Commander Sensor: the source
A small Linux computer with a Wi-Fi card that you build yourself. It scans, records and tests Wi-Fi networks, and you use it from a
phone, a laptop or any browser. This repository is the software that runs on it, so that you can read it and change it, on your own
or with an AI.

It belongs to sensor version **27.1.1**, a stable version.

| Board | Tried with 27.1.1? |
|---|---|
| **NanoPi Zero2** | yes: two boards updated, one with Intel BE200, one with Qualcomm WCN7850. The start from a new card was tried with 27.1.0 |
| **Raspberry Pi 5** | yes, updated |
| **Radxa Dragon Q8B** (experimental) | yes, updated. It can switch itself off: [known problems](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases) |
| **Radxa Cubie A7Z** (its own way to install) | yes, updated. In 1 of 13 starts, the first one after the update, its built-in Wi-Fi stayed off: [known problems](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases) |
| Raspberry Pi 4, Compute Module 4, WLAN Pi Pro, Radxa Cubie A7S (its own file) | not with this version, only with earlier ones |
| Compute Module 5 | does not work |
| WLAN Pi Go with 8 GB | no image from us. [Build one yourself](boards/wlanpi-go/README.md): never tried on a real Go, no support |

| I want to … | Go to |
|---|---|
| use a sensor | [wlancommander.com](https://wlancommander.com/guides/unified-sensor-image/) |
| **download the image for the memory card** | **[wlancommander.com/downloads](https://wlancommander.com/downloads/)**: always the current version and the right file |
| get a checksum or the sources of an image | [Releases](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases). For a new card take the file ending in `-factory.img.xz`; `-ota` is only for updates |
| build one and make it do something new | below, and [class/](class/README.md) |
| print a case for the NanoPi Zero2 | [hardware/nanopi-zero2-magsafe-case/](hardware/nanopi-zero2-magsafe-case/README.md), with files for Bambu Studio |
| report a fault or send a change | [CONTRIBUTING.md](CONTRIBUTING.md) |
| let my AI work with this repository | it reads [AGENTS.md](AGENTS.md) by itself. Start it in this folder |
| find the small ESP32 boards | [wlan-commander-esp32](https://github.com/WiFivomFranMan/wlan-commander-esp32) |

## Build one: 40 minutes of work, plus the download
**Parts:** NanoPi Zero2 with case · Intel BE200 Wi-Fi card (M.2, "No vPro") · 2 short antenna leads MHF4 to RP-SMA · 2 antennas RP-SMA ·
32 GB memory card (A2) · a USB-C cable that carries data. The [guide](https://wlancommander.com/guides/unified-sensor-image/) has
the exact parts, the pictures and the other boards.

1. **Write the card.** [Download](https://wlancommander.com/downloads/) the file ending in `-factory.img.xz` (2 GB) and write it with Raspberry Pi
   Imager or balenaEtcher. This erases the card. To see first whether the download is whole, compare its number with the one in the
   `.sha256` file: Mac `shasum -a 256 FILE`, Linux `sha256sum FILE`, Windows `certutil -hashfile FILE SHA256`.
2. **Open the case.** Take the antennas out that came with it.
3. **Wi-Fi card in:** at an angle, press down, one screw.
4. **Two antenna leads.** Straight down on the connector until it clicks. This is the only hard step. Never pull on the lead.
5. **Thermal pad on the card, lid on.** No lead under the lid.
6. **Memory card in, then the USB cable to your laptop.** On a new card the page opened after
   a little over two minutes. **Leave the sensor plugged in for ten minutes after its very first start:** it is still preparing the card.
7. **Open `https://198.18.42.1`.** The browser warns once: every sensor makes its own certificate. The setup code fills itself in. Choose
   your own password: at least 8 characters, better 12 or more, no colon (:). There is no default password.

SMA and RP-SMA screw together but don't connect. Look inside: leads and antennas must both be RP-SMA.

## Put your own change on it
Get this repository first (about 8.5 MB):
```
git clone --depth 1 https://github.com/WiFivomFranMan/wlan-commander-sensor
cd wlan-commander-sensor
```
[class/README.md](class/README.md) explains every step, also for Windows.

First a tool of your own. From the laptop, with the sensor on the cable:

```
ssh wlanpi@198.18.42.1 "mkdir -p mytool"
scp class/01-saved-capture/mytool.py class/01-saved-capture/clinic.pcap class/03-service/page.py class/03-service/mytool.service class/03-service/install.sh wlanpi@198.18.42.1:mytool/
ssh wlanpi@198.18.42.1 "sudo sh mytool/install.sh"
```

Open `http://198.18.42.1:8088`. That page is yours: change `page.py`, copy it again, run the last line again.
`sudo sh mytool/install.sh remove` takes it away.

To change the sensor's own web page or API, use [`wc-try`](class/change-the-sensor/README.md). It keeps the original and puts it back
if your version doesn't start. No image has to be built for any of this.

## What is not here
The Linux kernel, the tools that build the memory card image, and large files made by others. They are in the source archive of each
[release](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases). You can't build an image from this repository.
Details: [LICENSES.md](LICENSES.md).

## Please
Use it on networks that are yours or that you may test. Don't publish captures of other people's networks.
Changes and questions: [CONTRIBUTING.md](CONTRIBUTING.md). Own code: [MIT](LICENSE). Parts by others keep their licences.

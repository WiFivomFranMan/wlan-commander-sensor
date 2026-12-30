# WLAN Pi Go: build an image yourself
> **Community build. We don't publish an image of its own for the WLAN Pi Go any more. What you make here was never tried on a real Go by us, and we give no support for it.**
> If it works for you, or doesn't: [tell us](../../CONTRIBUTING.md). A change that makes it better is welcome.

The software still knows the Go: its board profile, its device tree and its Wi-Fi card are in every image. What does not fit is the size.

## If you keep the old system
**Our old images for the WLAN Pi Go, 1.0.1 and 1.0.2, and the WLAN Pi+ image 25.10.2 each came with one finished web certificate.** It is the same on every device that uses that image, and its key was
in the public download. Somebody in the same network can therefore pretend to be your device's web page and read what you type there. Do two things once, over SSH: choose your
own password, and make a certificate of its own. [Both commands are here](https://wlancommander.com/sensors/wlanpi-go/). On a Go, an update of the old system brings the shared certificate back: make your own again then.

## Which Go do you have?
On the running Go: `lsblk -b -d -o NAME,SIZE` and `free -m`.

| Built-in memory | What to do |
|---|---|
| 16 GB or more (a Compute Module 4 that somebody exchanged) | Use the normal image: the file ending in `-factory.img.xz` from the [releases](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases). It needs 15,085,862,912 bytes. We last ran it on such a Go in November 2026, with an older version |
| 8 GB (as sold), with 1 GB of RAM | Make a smaller one, below |

## What you get with 8 GB
| | Normal | Small |
|---|---|---|
| System | twice, 4.6 GB each | once, 2.8 GB. The second place stays empty |
| Your files | at least 4 GB | 1 GB, grows to about 1.5 GB at the first start |
| Update from the web page or the app | yes | **no.** A new version is a new image, and that erases the Go. Copy your files off first |
| Going back after a failed update | by itself | no |

**Left out:** the browser for a screen on the sensor, recovery files for the normal layout, firmware for other processors, and the source code of the ESP32-C5 firmware. `LEAVE_OUT` at the top of [make-image.py](make-image.py) is the list.

Everything else is the published system, with two small changes in its programs: the sizes in `layout.py`, and no browser in `wc_package_storage.py`. Like every
image, it makes its own web certificate and its own setup code at the first start. No two sensors share them.

## 1. Keep a way back first
**We no longer offer the old Go image for download. So copy yours before you write anything.**
1. Put the Compute Module 4 into USB boot mode, and start Raspberry Pi's [`rpiboot`](https://github.com/raspberrypi/usbboot) on your computer. How to get the Go into that mode is not in our notes; ask the WLAN Pi community.
2. The memory of the Go appears as a disk. **Find its name by its size, about 7.8 GB. The wrong name erases your computer.** Linux: `lsblk`. Mac: `diskutil list`.
3. Copy it all, and keep the file somewhere else (Linux, with the right name in place of `sdX`):
   ```
   sudo dd if=/dev/sdX of=my-old-go.img bs=4M status=progress
   sha256sum my-old-go.img
   ```
To go back, write `my-old-go.img` in the same way as the new image.

## 2. Make the image
You need Linux (a virtual machine is fine), 12 GB of room, about two minutes, and these programs:
```
sudo apt install python3 openssl xz-utils e2fsprogs dosfstools mtools fdisk rsync
```
Get two files from the [releases](https://github.com/WiFivomFranMan/wlan-commander-sensor/releases) into one folder: `wlan-commander-sensor-27.1.1-ota.img.xz`, and the same name with `.sig` at its end.
The tool checks the signature before it unpacks anything. Then, in the folder of this repository:
```
sudo python3 boards/wlanpi-go/make-image.py ~/Downloads/wlan-commander-sensor-27.1.1-ota.img.xz go.img
```
It stops when a newer version no longer fits what it knows. Then the sentence says which file to look at.

## 3. Write it
Start `rpiboot` again and look at the disk's name again. Then write `go.img` to it with Raspberry Pi Imager ("Use custom"), or on Linux:
```
sudo dd if=go.img of=/dev/sdX bs=4M conv=fsync status=progress
```
**This erases the Go.** Leave the USB boot mode, and connect the Go to a computer with its USB-C cable.

## 4. The first start: look at these
Give it ten minutes. Then open `https://198.18.42.1`, enter the setup code and choose a password. After that, over SSH:

| Look at | Right |
|---|---|
| `cat /run/wc-board/board` | `wlanpi-go`. With `raspberry-pi-cm4` it did not recognise the Go: stop here and tell us |
| `systemctl --failed` | an empty list |
| `df -h / /data` | at least 400 MB free on `/` |
| `free -m` | with 1 GB of RAM, more than 150 MB available after ten minutes |
| a scan, then a short capture | networks on every band, and a file under Results |
| restart it twice from the web page | it comes back without pulling the cable. Older versions had a fault here |

**It does not start?** Write `my-old-go.img` back.

## What was tried
With sensor 27.1.1, in an emulator (QEMU, 1 GB of RAM, as a Compute Module 4 without the Go's own parts): the image starts, the first setup and the sign-in work, no service fails, and it comes back after
a restart with the same certificate. 540 MB were free on `/`, and about 590 MB of the RAM.
**Not tried:** a real Go, its Wi-Fi card, its USB connection, its restart, and how much memory is left in real work.

## If you give your image to others
It holds programs under the GPL and other licences. Offer their source with it: the source archive of the same release, and `c5-all-in-one-source.tar.xz` out of the normal image. Give your version another name, and say that it isn't ours.

## More than that
Another kernel, other packages, or two systems with updates: that needs the whole build. Its scripts and the kernel changes are in the source archive of each release. The board profile is `packaging/unified/board_profile.py` there.
Two systems don't fit comfortably: with 2,816 MiB each, about 1 GB is left for your files, and the published updates still don't fit into such a place.

# Signing in on a screen or serial console
A keyboard and screen (`tty1`), or the serial console on boards that have one, ask for a user name and password.

| State of the sensor | Who can sign in there |
|---|---|
| Not set up yet | nobody. The first start replaces the image's password with a random one, and `root` is locked. The prompt shows the setup code and the addresses to open |
| Set up | `wlanpi`, with the owner's password. It has full `sudo` |
| Password forgotten | nobody. See below |

Images up to 2.1.60 opened a root shell on every console without a password. That came from the base image, Armbian, which signs in
as root until its own first-login script has run. `console_login.install` removes it. `console_login.validate` refuses an image that
signs in without a password by any route, and also one without a login prompt: the console is how a sensor without a network is repaired.

## Forgotten password
**A sensor with a memory card.** Any computer works, and the sensor keeps its files and settings.
1. Turn the sensor off and put the card in a computer. It shows the drives `CONFIGFS`, `BOOT1FS` and `BOOT2FS`. If the computer offers to
   format another part of the card, say no.
2. On the small drive, `CONFIGFS`, make a folder named `WC-RESET`. Eject the card.
3. Put it back and start the sensor. It asks for setup, like a new one. The code is on its panel, on a screen above the login prompt, or
   filled in by itself over the USB cable. Without any of these, wait two minutes, turn the sensor off and read `WC-SETUP.TXT` on the same drive.
4. Enter the code and choose a new password.

The folder works once. SSH keys and API keys keep working: if somebody else got in, remove those too.
Images up to 2.1.60 ignore the folder.

**A sensor with built-in storage** has no card to take out, and no tested reset that keeps the data.

**If somebody else gets the card:** the folder is enough to take the sensor over. It gives them nothing new. The card is not
encrypted, so a Linux computer can read everything on it anyway. The owner notices, because their password stops working.

## The setup code
While a sensor waits for setup, `wc_identity` writes the addresses and the code to `/run/wc-setup/issue`, which the login prompts show.
After the setup the screen is cleared.

Over the USB cable the code fills itself in. An address alone would be no proof, because another network can use `198.18.42.x` too.
Two things have to agree:
- `20-usb0.network` sends every answer to `198.18.42.x` out of `usb0`, whatever other networks say.
- `wc_identity.over_usb` looks where an answer would go before the page gives out the code.

## Files on the card that can't be used
| File | What happens | Where the reason is |
|---|---|---|
| `WC-SEED.TXT` that can't be read | the sensor makes its own code | `WC-SETUP.TXT`, above the new code |
| `WC-CONF.TXT` that is damaged, or for another version or board | nothing of it is used; the setup goes on | `WC-SETUP.TXT` and the login prompts |
| `wc-wifi.txt` with a mistake (Cubie boards) | not used and not deleted | `WC-WIFI-PROBLEM.TXT` |

A byte order mark, Windows line ends, empty lines and a missing last line end are fine.

## How the reset works
`wc_identity._reset_from_card` runs at every start of a sensor that is set up.
- It looks only at partition 1 of the disk that holds `/data`, never for the name `CONFIGFS`: a USB stick could have that name.
- It reads the folder without mounting it, because the updater refuses to work on a mounted `CONFIGFS`.
- `WC-RESET` may be a folder or a file, in upper or lower case.
- Order: delete the request, write the new code to the card, read the card again, then change the login. If the request can't be
  deleted, nothing changes. After a power cut either the old password or the new code works.
- A fault with the card goes to the journal, and the sensor starts as usual.
- The setup record is replaced, never removed: without one the sensor would accept a first-boot bundle again, which can add SSH keys.
- RADIUS, dashboards and automation wait during the setup and start again after it.

Tests: `tests/test_console_login.py`, `tests/test_card_password_reset.py`, `tests/unified-identity.py`.

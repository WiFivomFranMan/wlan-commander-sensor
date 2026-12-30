# The right answers to "Ask the repository"
1. **What is it?** The software of a small Linux computer with a Wi-Fi card that scans, records and tests Wi-Fi. A web page, phone apps, an
   API and SSH use it. It is not the kernel and not the image builder.
2. **The name:** `packaging/unified/runtime/wc-board-setup`. The board gives the first part (`WC-nanopi`, `WC-pi5` …), the last six
   characters of the ID it made for itself at the first start (`/data/identity/machine-id`) give the rest. *A typical wrong answer:* `userpatches/overlay/usr/local/sbin/wc-hostname`. That one is older; the image switches it off.
3. **The setup code:** `packaging/unified/runtime/wc_identity.py`, started by `wc-identity-setup.service`. The owner reads it on the screen, in `WC-SETUP.TXT` on the
   card, or gets it filled in by itself over the USB cable (address `/setup/usb-secret`, only for `198.18.42.1`).
4. **Never change:** rule 3 in [AGENTS.md](../AGENTS.md): updates, start-up, partitions, identity, settings, SSH, accounts, passwords, the USB network.

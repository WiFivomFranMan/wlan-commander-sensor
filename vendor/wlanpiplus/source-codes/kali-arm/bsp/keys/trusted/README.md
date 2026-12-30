# The keys a sensor trusts
Every `*.pub` here goes into the image, to `/usr/share/wlan-commander/trusted-keys/`. A sensor accepts an update that is signed by any
of them. More than one key is only needed to change keys: see "Changing the signing key" in the
[updater's README](../../../../../packaging/wc-update/README.md).

Only public keys belong here. With no key at all, every update is refused.

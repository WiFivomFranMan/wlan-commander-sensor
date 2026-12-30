Real output of `chronyc -n -c -m tracking sources authdata`, chrony 4.6.1-3+deb13u2 on Debian 13, started with `chronyd -x`:

- `synced`: three NTP servers, 216.239.35.0 selected.
- `unsynced`: no usable source yet; an NTS server that can't be reached is configured.
- `stale`: every source deleted, while tracking still names the old reference.
- `manual`: `manual on` and `settime`.

The addresses are public time servers of Google and Cloudflare.

# Tailscale as an owner-controlled component

The owner decides about Tailscale's settings and version, and an image update never undoes that. It works with
Tailscale's own control server and with an own one (Headscale), with an auth key or a sign-in in the browser.

This is the contract for the web console and the phone apps. The code is `packaging/unified/runtime/wc_tailscale.py`; the
console's card is `packaging/unified/console/src/tailscale.tsx`.

## What the owner controls

| | Where | Notes |
| --- | --- | --- |
| Settings | `/data/settings/tailscale/settings.json` (schema 1, 0600) | Full fidelity, below. Connect builds `tailscale up` from them |
| Auth key | `/data/settings/tailscale/auth-key` (0600) | Optional. Never returned by any API, never logged, never on a command line: `up` gets `--auth-key=file:<path>` |
| What Commander last applied | `/data/settings/tailscale/applied.json` | Used to decide `--reset`, and to tell a hand-made change from Commander's own |
| Enrollment | `/data/settings/tailscale/state/` | Unchanged: tailscaled's own state on DATA |
| Last upgrade result | `/data/settings/tailscale/upgrade.json`, live progress in `/run/wc-tailscale/upgrade.json` | |

All of it is on DATA, so it survives reboots, slot switches and image updates.

### `settings.json`, schema 1

```json
{
 "schema": 1,
 "control_url": "https://controlplane.tailscale.com",
 "hostname": "",
 "accept_routes": false,
 "advertise_routes": [],
 "advertise_exit_node": false,
 "exit_node": "",
 "exit_node_allow_lan_access": true,
 "ssh": false,
 "accept_dns": false,
 "advertise_tags": [],
 "managed_by_owner": false,
 "version_policy": "image"
}
```

| Field | Rule | `tailscale up` flag |
| --- | --- | --- |
| `control_url` | Any `https://` URL without credentials, query or fragment. `login.tailscale.com` and `controlplane.tailscale.com` both normalise to the default | `--login-server=<url>`, only when not Tailscale's own |
| `hostname` | Empty (the sensor's hostname) or one DNS label, at most 63 characters | `--hostname=`, only when set |
| `accept_routes` | bool | `--accept-routes=` |
| `advertise_routes` | Up to 64 subnets, network address only (`10.0.0.1/24` is refused). `0.0.0.0/0` and `::/0` are refused: use `advertise_exit_node` | `--advertise-routes=a,b` |
| `advertise_exit_node` | bool; not together with `exit_node` | `--advertise-exit-node=` |
| `exit_node` | Empty, a tailnet IP, or a node name | `--exit-node=` |
| `exit_node_allow_lan_access` | bool, default **true**, so the sensor stays reachable on its LAN while it uses an exit node | `--exit-node-allow-lan-access=`, only when `exit_node` is set |
| `ssh` | bool (Tailscale SSH) | `--ssh=` |
| `accept_dns` | bool; true lets the tailnet set the sensor's resolver | `--accept-dns=` |
| `advertise_tags` | Up to 32 of `tag:` + letter + letters/digits/dashes | `--advertise-tags=a,b`, only when set |
| `managed_by_owner` | bool. See [Managed by me](#managed-by-me) | |
| `version_policy` | `image`, `vendor-latest` or `pinned:<version>`. See [Version policy](#version-policy) | |

**An owner who changes nothing** gets exactly this command:

```
tailscale up --json --timeout=5s --accept-dns=false --accept-routes=false --ssh=false --advertise-routes= --advertise-exit-node=false --exit-node=
```

**`--reset`.** Once the settings, or what Commander last applied, differ from the defaults, connect
adds `--reset`. Without it `up` refuses to drop a non-default setting it is not given ("changing
settings via 'tailscale up' requires mentioning all non-default flags"), so clearing a hostname or a
route would fail.

**Changing the control server** of an enrolled node adds `--force-reauth`: it is a new sign-in on the
new server. The card says so beside the field.

**Browser and OIDC sign-in** keep using the `login_url` flow. The control server returns the URL, so
Headscale's `https://<server>/register/…` page (and its OIDC redirect) works unchanged. `login_url`
is shown only for `https` pages on `login.tailscale.com`, the configured control server's host, or
the host of the control server the daemon is actually using.

## Status: `GET /api/v2/commander/integrations/tailscale`, `wc-tailscale status`

The existing schema 1 object, with fields added. Everything is read defensively: unknown fields in
`tailscale status --json` and `tailscale debug prefs` are ignored, and anything that does not parse
reads as unavailable. It is never guessed.

```json
{
 "schema": 1,
 "available": true,
 "enabled": true,
 "state": "connected",
 "addresses": ["100.64.0.1", "fd7a:115c:a1e0::1"],
 "dns_name": "bench-1.lab.example",
 "login_url": "https://headscale.example.net/register/…",
 "adoption_required": false,
 "enrolled": true,
 "managed_by_owner": false,
 "control_url": "https://headscale.example.net",
 "settings_applied": true,
 "adoption": null,
 "settings": {"control_url": "https://headscale.example.net", "hostname": "", "…": "…", "auth_key_set": true},
 "settings_error": null,
 "version": {"policy": "vendor-latest", "installed": "1.106.0", "held": false, "image": "1.104.1", "pinned": null},
 "upgrade": null
}
```

| Field | Meaning |
| --- | --- |
| `state` | `disabled`, `connected`, `connecting`, `needs_login`, `needs_approval`, `disconnected`, `unavailable` or `unsupported`, as before. With `managed_by_owner`, `unavailable` reads **"Managed by you · status unavailable"** |
| `enrolled` | The node has a login, so **Sign out** has something to act on: `connected`, `connecting`, `disconnected` or `needs_approval` (signed in, waiting for the tailnet administrator). `false` after `logout`, and `false` for `needs_login`, including a sign-in link that was never used. A stopped daemon is never started to ask: its state file is read instead (a login leaves a current profile with a node ID and node key; `logout` removes it). A state file in a format the console does not recognise reads `true`, so Sign out stays available. |
| `login_url` | From the browser API (owner session) and `wc-tailscale status --login`; plain `wc-tailscale status` omits it |
| `control_url` | The control server the **daemon** is using, from `tailscale debug prefs`; `null` when the daemon does not answer |
| `settings_applied` | `true` when the daemon's preferences match `settings`, `false` when saved settings are waiting for connect, `null` when unknown |
| `adoption` | `null`, or why the console must ask before changing anything: `{"reason": "legacy_state"}` (an enrollment in `/var/lib/tailscale` from an earlier image) or `{"reason": "foreign_prefs", "control_url": "…", "differences": ["control_url", "hostname"]}` (someone ran `tailscale up` by hand). Always `null` in managed mode |
| `settings` | `settings.json` plus `auth_key_set`. Never the key |
| `settings_error` | A damaged `settings.json` reads as the defaults plus this sentence; changing anything is refused until the settings are saved again |
| `version` | `installed` from dpkg, `held` from `apt-mark hold`, `image` from the image's build receipt, `pinned` when the policy is a pin |
| `upgrade` | The running upgrade's progress, or the last result (below) |

## Changing Tailscale

All browser routes require the owner session and CSRF; integration credentials get 403.

| Route | Body | Does |
| --- | --- | --- |
| `POST /integrations/tailscale` | `{"action": "connect"}` | Applies the settings (connect, or re-apply when connected) |
| | `{"action": "disconnect"}`, `{"action": "logout"}` | As before |
| | `{"action": "adopt", "mode": "manage_myself"}` | "Keep managing it yourself": turns on managed mode. Nothing else changes |
| | `{"action": "adopt", "mode": "commander"}` | "Let Commander manage it": a legacy enrollment is copied to DATA first (original kept); then the daemon's current preferences become the settings, so the next connect changes nothing |
| `PUT /integrations/tailscale/settings` | Any subset of the settings, plus `auth_key` (string) or `clear_auth_key: true` | Saves. Never touches the daemon; the card's "Save and apply" follows it with `connect` |
| `POST /integrations/tailscale/upgrade` | `{}` or `{"to": "1.106.0"}` | Starts an upgrade job (below) |

Every route returns the status object, except `upgrade`, which returns the upgrade progress. A
refusal is HTTP 400 with `detail` written for the owner: show it verbatim. No refusal ever contains
the auth key or CLI output.

**Connect refuses an enrollment it did not make.** If `adoption` is set, connect answers 400
("This sensor's Tailscale was set up outside the console (control server …). Choose …") and runs
nothing, so a hand-made Headscale enrollment is never reset to the console's settings.

**"Let Commander manage it" refuses what it cannot represent.** An enrollment using `shields-up`,
`snat-subnet-routes=false`, `operator`, `webclient`, `posture-checking`, `advertise-connector`,
advertised services or a non-default `netfilter-mode` is not imported, because Commander's next
connect would reset it. The reason names the options; the owner keeps managing it, or removes them.

### Managed by me

With `managed_by_owner`, the console never runs `up`, `down`, `logout` or adopt, and never changes
the unit's enablement: every `POST /integrations/tailscale` action answers 400. Status stays
available, read-only. Settings can still be saved (including turning managed mode off). `upgrade`
still works, because it is a separate explicit action with its own health check and revert.

### CLI (`/usr/local/sbin/wc-tailscale`, root): the phones' route

The phones reach the sensor over SSH as the login and run these with `sudo -n`. They are exactly
the console's actions, and `/etc/sudoers.d/wc-tailscale` (`phone_sudoers.py`) allows exactly these
and nothing else; `upgrade-job` in particular is never allowed, because it must run as its own unit
rather than in an SSH session that a phone can drop.

| Command | Same as | Prints |
| --- | --- | --- |
| `wc-tailscale status` | — | The status object, without `login_url` |
| `wc-tailscale status --login` | `GET /integrations/tailscale` | The status object with `login_url`, for the card's sign-in button |
| `wc-tailscale settings show` | `settings` in status | `{"schema": 1, <settings>, "auth_key_set": bool, "settings_error": null}`. Never the key |
| `wc-tailscale settings set --file F [--auth-key-file K] [--clear-auth-key]` | `PUT …/settings` | The status object |
| `wc-tailscale connect` / `disconnect` / `logout` | `POST {"action": …}` | The status object |
| `wc-tailscale adopt --mode manage_myself` / `--mode commander` | `POST {"action": "adopt", "mode": …}` | The status object |
| `wc-tailscale upgrade` / `upgrade --to VERSION` | `POST …/upgrade` | The upgrade progress object |
| `wc-tailscale upgrade-status` | `upgrade` in status | The progress or last result, or `null` |
| `wc-tailscale baseline` | — | wc-update stage's baseline (read-only) |
| `wc-tailscale health --control-url URL [--wait SECONDS]` | — | wc-update confirm's check lines, `name<TAB>ok|FAIL<TAB>detail` |

A refusal exits non-zero with `Tailscale: <reason>` on stderr, and prints nothing on stdout. The
reason is written for the owner and never contains the key or CLI output. A malformed command
answers `Tailscale: usage: …`. Every change holds the sensor's maintenance reservation for its duration, so a
sensor running a capture or another job answers `Tailscale: Busy: <job>; stop that job first`.

**Changing settings from a phone.** Copy the files over SFTP into `/data/home/wlanpi`, then run
`settings set`:

```
sftp> put tailscale-settings.json /data/home/wlanpi/tailscale-settings.json
sftp> put tailscale-key /data/home/wlanpi/tailscale-key
$ sudo -n /usr/local/sbin/wc-tailscale settings set --file /data/home/wlanpi/tailscale-settings.json \
      --auth-key-file /data/home/wlanpi/tailscale-key
```
The two mentions of `tailscale-key` belong together: leave both out when no key is set.

- The settings file is a `settings.json` with `"schema": 1` and any subset of the fields; the rest
  keep their saved values, as `PUT` does. `auth_key_set` is ignored. An `auth_key` field is refused:
  the key goes in its own file.
- The key file holds the key text only; a trailing newline is fine.
- The key file is deleted as soon as it is read, whether or not the key is valid, so a refusal means
  sending it again. The key is kept only as the 0600 `auth-key` on DATA.
- Both files must be regular files directly in `/data/home/wlanpi` (no subdirectory, no symbolic
  link), named with letters, digits, dots and dashes, at most 64 KiB. Anything else is refused
  before it is read.
- `--clear-auth-key` deletes the saved key; it cannot be combined with `--auth-key-file`.

The login may also use `sudo` for everything (`/etc/sudoers.d/wlanpi-nopasswd`). This list grants nothing beyond that; it says
what the phones need.

## Version policy

| Policy | Image update | Upgrade action |
| --- | --- | --- |
| `image` (default) | The image's version replaces the owner's, as before. Tailscale stays out of carry-over | Refused: an upgrade would be undone by the next image update |
| `vendor-latest` | Tailscale leaves the curated set. The owner's version is carried when it is newer than the new image's, like any upgraded package; a newer image version wins | Installs the newest version the configured sources offer, or `--to` |
| `pinned:<version>` | The pinned version is carried **even when the new image ships a newer one** (installed with `--allow-downgrades` at staging) | Needs `--to`; on success the pin moves to that version |

A pin must name the installed version (`PUT … {"version_policy": "pinned:1.104.1"}`); to pin
another one, upgrade to it under `vendor-latest` or the current pin.

`wc_userlayer` reads the policy from `settings.json` directly; an unreadable or invalid file is
`image`. The carried package's exact `.deb` goes into `/data/user-layer/debs` like any other, and
the preflight's offline APT simulation test-installs it against the new base, so a pinned version
the new image's libraries cannot run is a `package_unresolvable` blocker before the slot is touched.

The vendor apt source and keyring ship in the image (`/etc/apt/sources.list.d/tailscale.list`,
`/usr/share/keyrings/tailscale-archive-keyring.gpg`). What carry-over does with the owner's changes
to them (tested in `tests/unified-userlayer.py`, `Components`):

- an edited `tailscale.list` (another track), or a new file under `/etc/apt/sources.list.d`,
  `/etc/apt/keyrings` or `/etc/apt/preferences.d`, is carried as an `/etc` change;
- a replaced `/usr/share/keyrings/tailscale-archive-keyring.gpg` is a modified base file: the new
  image's key is used. Put an owner key in `/etc/apt/keyrings` to have it carried;
- `apt-mark hold` is carried (below).

### Holds

A held package is "hold ok installed" in dpkg's status. It counts
as installed, the hold is recorded, and staging re-applies `apt-mark hold` in the new slot to
every held package the slot has (`receipt.holds`). The preflight adds a note per held package. The
upgrade action refuses a held Tailscale; the console never overrides a hold.

## Preflight note rows

Component rows use the existing `notes` list of the preflight report (schema 2, unchanged). Each
has the usual `item` and `result`, plus an additive `component` object for structured rendering:

```json
{"item": "tailscale",
 "result": "Tailscale 1.106.0 (yours) kept; the image ships 1.104.1",
 "component": {"name": "Tailscale", "policy": "vendor-latest", "yours": "1.106.0", "image": "1.104.1", "outcome": "kept"}}
```

| `outcome` | `result` |
| --- | --- |
| `kept` | `Tailscale 1.106.0 (yours) kept; the image ships 1.104.1`, or `(pinned)` for a pin |
| `image` | `Tailscale will update 1.104.1 → 1.106.0 from the image; your settings are kept` |
| `image` | `Tailscale 1.104.1 from the image replaces your 1.106.0 (version policy: image version); your settings are kept` |
| `removed` | `the new image does not include Tailscale, and your 1.104.1 is not carried (version policy: image version)` |

No row when the version does not change. A held package adds
`{"item": "<package>", "result": "held (apt-mark hold); it is held on the new image too"}`.

## Upgrade job

`upgrade` validates, then runs `wc-tailscale upgrade-job` as the transient unit
`wc-tailscale-upgrade` (`systemd-run`, as `wc-monitoring` does), so a phone disconnecting cannot kill
it halfway. It holds the maintenance lease. Steps:

1. Keep the exact `.deb` of the installed version, verified against dpkg's file digests, from the
   user-layer cache, the APT archives, or `apt-get download`. No copy, no upgrade.
2. `apt-get update`, then the target: `--to`, which must be offered by the sources, or apt's candidate.
3. `apt-get download` into `/data/package-cache/archives` (apt's normal signed-index check), and check
   its Package, Version and Architecture.
4. `apt-get install` it. The DPkg hook records it for carry-over.
5. Health: the daemon is running and uses the **same control server** as before; connected if it was
   connected, still signed in if it was signed in, `needs_login` still fine if it was `needs_login`.
   Waits up to 60 s. A service that was not running is only version-checked and left stopped.
6. On failure, reinstall the kept `.deb`, restart, and check again.

Progress and result (`upgrade` in status, `/run/wc-tailscale/upgrade.json`, and the final one also in
`/data/settings/tailscale/upgrade.json`):

```json
{"state": "checking", "from_version": "1.104.1", "to_version": "1.106.0", "time": 1792595054.2}
{"state": "upgraded", "version": "1.106.0", "from_version": "1.104.1", "to_version": "1.106.0",
 "detail": "Tailscale 1.106.0 installed; it reconnected to the same control server", "time": 1792595101.7}
{"state": "reverted", "version": "1.104.1", "from_version": "1.104.1", "to_version": "1.106.0",
 "error": "Tailscale 1.106.0 failed its health check: it uses control server https://controlplane.tailscale.com, not https://headscale.example.net; Tailscale 1.104.1 was reinstalled"}
```

States: `starting`, `preparing`, `downloading`, `installing`, `checking`, `reverting` (running);
`upgraded`, `unchanged`, `reverted`, `revert_failed`, `failed` (final). `failed` means nothing was
changed; `revert_failed` is the one that needs the owner.

## Image updates

`wc-update stage` records `baseline.tailscale` from `wc-tailscale baseline`, in the same
stage-time baseline as `radios` and `failed_units`:
`{"enrolled": true, "control_url": "https://headscale.example.net", "state": "connected"}`.
Enrolled means signed in, exactly as status's `enrolled` (`needs_approval` counts, `needs_login` does not), and also running, so confirm has a daemon to compare against.

`wc-update confirm` then adds `tailscale: still enrolled` to the same health-check list as
`no new failed units`, only when it was enrolled before: the
daemon is running on the trial, uses the same control server, and is still signed in in that same
sense (it need not be online yet; an unknown backend state is not signed in). It waits up to `WC_UPDATE_TAILSCALE_WAIT` (90 s). A missing or silent helper fails
the check. A failure is not committed and joins the same `wc-userlayer rollback` items as the
user-layer and failed-unit checks, for the one bounded reboot to the previous slot: a sensor reached only through Tailscale must not
wait for a power cycle.

## Tests
`tests/unified-tailscale.py`, `tests/unified-tailscale-api.py`, `tests/unified-userlayer.py` (`Components`) and the Tailscale cases in
`test_wc_update.py`. They replace Tailscale, apt and systemd. Settings, sign-in links and `--reset` were also tried in containers with
Headscale 0.26.1 and Tailscale 1.104.1. Not tried: a sign-in provider behind Headscale, and moving between two real control servers.

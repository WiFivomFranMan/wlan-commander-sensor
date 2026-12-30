# wc-update: how a sensor updates itself

`wc-update` looks for a new version, downloads it, checks its signature and writes it to the half of the memory card that is
not in use. **It never installs on its own.** The owner presses Install; then the sensor restarts once into the new version,
tests itself, and either keeps it or goes back.

| | Image | Package |
|---|---|---|
| File | signed `.img.xz` | signed `.deb` |
| Written by | `update-alternate-partition`, then `tryboot-alternate` | `wc-install-deb` |
| Restart | one, when the owner says so | none |
| If it goes wrong | the sensor starts the previous version | the installer reports the state and stops |

An update can come from the internet or from a phone. Only the way it arrives differs: the check and the writing are the same.
The sensor never takes a phone's word that a file is good.

A sensor with the old two-partition layout can't take an image. It reports `reflash_required`, still takes packages, and does
not download images it can't use.

## From check to committed
```
idle ─► up_to_date
     ─► reflash_required                 no second system half on this card
     ─► prerequisite_required            another version has to be installed first
     ─► update_available ─► downloading ─► downloaded
                                              │   the owner, or a phone that brought the file
                                              ▼
             verifying      hash first, then the signature        ─► failed
             staging        written to the unused half            ─► failed
             ready          nothing more happens without the owner
                                              │   the owner presses Install
                                              ▼
             safety checks                                        ─► ready, with the reason
             installing     one restart
             confirming     the new version tests itself
              ├─ healthy    committed: it starts from now on
              └─ not        failed: one restart, and the previous version is back
```

**Going back needs no repair code.** A version that was not committed is started only once; the next restart takes the old one.
`confirm` asks for that restart when a check fails. `wc-trial-guard` asks for it when the new version hangs before its checks:
at once in repair mode, otherwise after 45 minutes. Please don't add a second way to repair a failed trial.

**The owner is told why.** An update that did not stay is in `last_update` (`version`, `from_version`, `message`, `at_ms`) until
the next one is prepared or kept.

## Commands
```
wc-update check                  compare the installed version with the published one
wc-update download               fetch the file and its signature; check and write nothing
wc-update stage [FILE]           check the file, then write it to the unused half
                                   without FILE: the downloaded one
                                   --version --sha256 --signature   for a FILE from elsewhere
                                   --allow-downgrade  --reinstall
wc-update discard                forget the prepared update, so that it can be downloaded and prepared again
wc-update install [--force]      safety checks, then restart into it
wc-update confirm                run at every start: test and commit, or go back
wc-update status                 print update.json
wc-update daemon [--once]        check and download now and then; it has no way to install
```
For all: `--catalogue PATH|URL`, `--json`, `--dry-run` (only `check`, `status`, `install` and `confirm`).
`--dry-run install` only runs the checks and says what would stop the restart (`checks`, `reason_kind`, `reason`).
Exit 1 means that the command failed, not that there is no update.

## What keeps an old version out
A signature says who made an image. It does not say that it is the right one: an older image has a perfect signature too.
So the version is checked as well:

| Check | Catches |
|---|---|
| Not newer than the installed version: refused | a catalogue that offers an old version |
| The install floor: the highest version this sensor ever committed | an old version after somebody wrote an even older card |
| Hash, file name, and the version written inside the image | a catalogue that names one version and links another |

There is no setting that allows a downgrade, only `--allow-downgrade` for one command. The floor does not use the time, because
some boards have no clock that survives a power cut.

## Changing the signing key
A sensor accepts every key in `/usr/share/wlan-commander/trusted-keys/`. A new key has to arrive before it is used:

| Release | Holds | Signed with | Who can install it |
|---|---|---|---|
| N | old and new key | old | everybody |
| N+1 | old and new key | new | sensors that already have N |

So N+1 carries `minimum_supported_version` = N, and older sensors read "install N first", not "your download is damaged".

## Files
| Path | What |
|---|---|
| `/etc/wlan-commander-release` | product and version of the running system |
| `/etc/default/wc-update` | all settings, each explained there |
| `/run/wlan-commander/update.json` | the state, for the web page and the apps |
| `/data/updates/` | downloads; deleted when they are of no more use |
| `/data/wlan-commander/update/staged.json` | what is ready, and how this sensor looked when it was well |
| `…/pending-tryboot.json` | which version is on trial |
| `…/last-update.json` | an update that did not stay, and why |
| `…/install-floor.json` | the install floor |
| `…/downloaded.json` | which file already has the right hash |

`/data` is shared by both system halves, so these records survive the change from one to the other. A download folder in RAM is
refused. Files that were written in the last hour are never deleted: a phone may still be sending one.

## update.json, schema 1
```json
{"schema": 1, "state": "ready", "updated_at_ms": 1789571292583, "origin": "install",
 "product": "wlan-commander-sensor", "installed": "2.1.62", "latest": "27.1.0",
 "comparison": "update_available", "tier": "image", "image_updates": "supported",
 "progress": {"done": 1490000000, "total": 1610612736, "phase": "receiving"},
 "reason": null, "reason_kind": null,
 "checks": [{"name": "power", "ok": true, "detail": "external power present (usb)"}]}
```
- `state`: `idle`, `up_to_date`, `update_available`, `downloading`, `downloaded`, `verifying`, `staging`, `ready`, `installing`,
  `confirming`, `committed`, `reflash_required`, `prerequisite_required`, `downgrade_refused`, `failed`.
- `comparison`: `up_to_date`, `update_available`, `newer`, `unknown`, `unsupported`.
- `progress.phase`: `receiving`, `flushing`, `complete`. The network is often faster than the card, so after the last byte the
  sensor still writes for some seconds.
- `checks` and `boot` are there only when they were asked.
- `catalogue` holds the result of the last check. A check never overwrites the state of a running install.

**Use `reason_kind` in programs and show `reason` to people.** The wording of `reason` can change.

| `reason_kind` | Means | Try again? |
|---|---|---|
| `catalogue_unreachable`, `catalogue_invalid`, `download_failed`, `short_download`, `hash_mismatch` | the network, or a damaged file | happens by itself |
| `not_the_update` | something else answered, for example a hotel's sign-in page | when the network lets the sensor through |
| `no_space` | not enough room on `/data` | after making room |
| `signature_invalid` | the file does not match its signature | yes |
| `signature_unevidenced` | the signature does not match, and nothing says whether the file or the key is the reason | yes, once |
| `key_too_old` | the file is fine, but this sensor does not have the key that signed it | no: install a version between |
| `chain_invalid` | the certificate is wrong and the clock can be trusted | no |
| `verify_timeout` | the check did not finish; nothing is known about the file | yes |
| `image_cannot_verify`, `verifier_missing` | this sensor has no key or no checking program | no: the installed image is broken |
| `no_published_hash`, `version_mismatch` | a mistake in the catalogue | no |
| `already_installed`, `downgrade`, `below_install_floor` | not newer | only with the option |
| `newer_than_published` | this sensor is ahead of the catalogue | nothing to do |
| `unsupported_version` | below `minimum_supported_version` | after the version in between |
| `no_ab_layout` | no second system half | no; packages still work |
| `safety_check_failed` | see below | when the cause is gone |
| `jobs_running` | a capture, a test or a server uses a radio or a port; `reason` names it. The prepared update stays | when that is stopped |
| `held` | something of the owner's can't come along: `wc-userlayer report` lists it, `wc-userlayer choose` answers it | after the choice |
| `still_arriving` | only from `download`: an unfinished file is less than an hour old, so a phone may still be sending it | when it has arrived |
| `busy`, `trial_in_progress`, `restart_required` | another update is under way, or a restart is due | after it |
| `health_check_failed`, `commit_failed` | the new version did not pass, or could not be kept | prepare it again |
| `keeping_apps` | not a fault: restart 1 of 2, to carry the owner's software | happens by itself |
| `trial_returned` | the last update did not stay | prepare it again |
| `data_read_only`, `io_error` | `/data` can't be written | after a restart |

A slow card, a missing key and a damaged file need three different answers. Give a new kind of fault its own `reason_kind`.

## The checks
**Before the restart** (all of them, so the owner sees everything at once):

| Check | How |
|---|---|
| no capture or scan | a capture program is running, or a listening interface is up |
| no app connected | somebody uses port 31415. SSH does not count: the app starts the install over SSH |
| power | a supply is on, or the battery has 40 %. A board that reports no supply at all passes, unless `WC_UPDATE_REQUIRE_POWER=on` |
| the file is still good | hash and signature once more |

**Before the new version is kept** (always compared with how this sensor was before):

| Check | How |
|---|---|
| `wlanpi-core` answers | an HTTP reply below 500 on port 31415, within two minutes |
| the same radios | one driver for each physical card, not for each interface |
| no newly failed service | compared with the list from before |
| the owner's software, Tailscale and the local panel | if they were there before |

A USB adapter that was unplugged between preparing and installing is not expected any more. One that disappears after the restart
is, because an image with broken USB looks exactly like that.

## The signature check
`verify-artifact.sh FILE SIGNATURE` decides; its exit codes are fixed and listed at its top. The signature against a built-in key
always has to be right. The certificate chain (`.p7`) is checked only when the clock can be trusted: it is extra evidence, and
a sensor with a wrong clock must still be able to update.

## Tests
`bash vendor/wlanpiplus/packaging/wc-update/run-tests.sh`, or `python tools/test.py wc_update` from the top folder. They need no sensor:
a temporary folder plays one, and small scripts play the helpers. What they can't show is a real restart on a real board.

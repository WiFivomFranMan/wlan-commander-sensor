# How the owner's changes survive an update
An update writes a complete new system to the unused half of the card. Everything the owner changed on the old one is put on top of it
**before it starts for the first time**, or the update does not go ahead. The previous system stays as it was, as the way back.

If something can't be carried, the update stops before anything is written and says why. The owner can then drop that one item or stay
on the old version. Nothing is dropped silently.

## What is where
| | Examples | How it survives |
|---|---|---|
| On `/data`, shared by both halves | home folder, SSH identity, password, all settings, captures, Tailscale's login, the dashboards add-on | nothing to do |
| The owner's packages | installed, removed, or newer than in the image | installed again from saved `.deb` files |
| `/etc` | edited, added or deleted files; services turned on or off; accounts | three-way merge |
| Other files | `/usr/local`, `/opt`, `/srv`, `/root` | copied |
| Package data | `/var/lib`, `/var/opt`, `/var/spool`, `/var/www` | copied, unless it belongs to the image |

Not carried: `/tmp`, `/run`, `/var/log`, `/var/cache`, and the kernel with its modules. Anything unusual under `/var` is listed in the report.

## Step by step
The code is `wc_userlayer.py`, called by `wc_ab.stage` and `wc-update`.

1. **Describe the image.** Every image carries a list of all its files with hashes (`wc_base_manifest.py`), its own `/etc`, and its package
   list. Only a comparison with that list shows what the owner changed. Older images without a list have one in `base-images/<version>/`.
2. **Record** after each `apt` run and once at each start, never on a timer: which packages the owner added, removed or upgraded, and the
   exact `.deb` of each in `/data/user-layer/debs`.
3. **Preflight.** APT's own solver tries the packages against the new image, offline. Space, colliding files and account numbers are
   checked. The result is the report below. With an open conflict the update stops here, and the unused half is untouched.
4. **Stage.** The new system is written and its hash checked. Then, in a chroot where no service can start:
   accounts, packages, `/etc`, other files. A file changed by both sides is merged; where that is not possible the owner's file stays, and the
   new default is put beside it as `<name>.wc-new`. A receipt lists what was done.
5. **Trial.** After the restart, `wc-update confirm` checks that the packages are there and the services run as before. If not, the sensor
   restarts once into the previous system, which still has everything. This happens at most once for each prepared update, and never during
   a capture.

Files that the sensor itself writes to `/etc` are not the owner's changes. They are listed in `wc_userlayer.GENERATED`, and a test fails when
the code writes one that is missing there.

**Room:** the owner's changes have to fit into the new system with 512 MiB left free, and the saved packages into `/data` with 512 MiB left free.

**Held packages** (`apt-mark hold`) stay held. **Tailscale** follows its own [version policy](tailscale-component.md#version-policy).

**Cockpit** left the image with 2.1.36. An owner who had turned it on keeps it; for everybody else it goes without a word.

## The hand-back
An update is prepared by the *old* version. If that one is too old to know any of this, the new system starts without the owner's changes.
The previous system is still complete, so the new one looks into it, read-only, before anything is committed (`wc_handback.py`):

- **Nothing to carry:** the update is kept. This is the usual case.
- **Something to carry:** the new version puts its own updater into the previous system, as new files only, and restarts into it. That
  prepares the same update again, this time with everything, and restarts once more. The owner sees "restart 1 of 2".
- **It can't be done:** the sensor goes back to the previous version and says why.

There is one hand-back for each update, never a loop. If writing fails half way, the previous system is put back exactly as it was. A power
cut leaves the previous system in charge.

Progress is in `/data/wlan-commander/update/keeping-apps.json`, and as `keeping_apps` in `update.json`:

```json
{
 "schema": 1,
 "generation": "<root_sha256 of the update>",
 "version": "2.1.36",
 "from_version": "2.1.34",
 "state": "preparing | restarting | restaging | installing | confirming | waiting | done | not_needed | failed",
 "step": 1,
 "steps": 2,
 "message": "Preparing to keep your apps (restart 1 of 2)",
 "carried": {"packages": 2, "removed": 0, "etc": 3, "files": 1, "var": 4, "accounts": 1},
 "error": null,
 "rollback": false,
 "time": 1760920000.0
}
```

- `step` is the restart in progress or next: 1 for `preparing` and `restarting`, 2 for `restaging`,
  `installing` and `confirming`, and 0 otherwise.
- `rollback` is true only for `failed`, whose `message` starts "Update rolled back:". The same
  text is the rollback record's message.
- `waiting` means the update is staged with the owner's changes and needs the owner's install.
- Some fields are present only in some states: `attempts`, `debs` (the source of each `.deb`) and
  `backup`.

## When something goes wrong
| What | Then |
|---|---|
| Power cut while preparing | the unused half is written again next time; the running system is untouched |
| A package can't be installed in the new system | the update stops and names it |
| A saved `.deb` is missing or damaged | the exact version is downloaded; if that fails, the update stops with the reason |
| `/data` is too full to save packages | shown in the console at once; the owner's `apt` command is never made to fail |
| A merged file breaks a service | the trial fails, and the sensor goes back |

Tests: `tests/unified-userlayer.py`, `tests/unified-userlayer-choose.py`, `tests/unified-handback.py`, `tests/unified-ota-preflight.py`.

## Preflight report for the phones (wc-ota-preflight, schema 2)

What the updater decided at its last preflight. It is written to `/data/user-layer/preflight.json` when an
update is staged and when a trial hands back, and at no other time. The phones read it as the login with `sudo -n /usr/local/sbin/wc-userlayer report`.
That prints one JSON object, or `{"schema": 2, "state": "none"}` when no preflight has run. The
console reads the same object from `GET /system/user-layer` (`preflight`), and the
open conflicts of the version on offer from `GET /system/update` (`held`). Live update progress is
`/run/wlan-commander/update.json`, with `keeping_apps` during a hand-back.

Goldens, generated by the real `wc_userlayer.preflight` (APT's solver and the `.deb` record
replaced by recorded results), with a test that fails when the code and the files drift:
`tests/fixtures/ota-preflight/ready.json`, `blocked.json` and `uid-collision.json`. Regenerate with
`python3 tests/unified-ota-preflight.py --write`.

| Field | Meaning |
| --- | --- |
| `schema` | `2`. A new field may be added within a schema; a renamed or removed field bumps it |
| `artifact_sha256` | The update this report is for. Drop choices bind to it, so a choice never carries over to another update |
| `version`, `from_version` | The update's version and the running image's |
| `time` | When preflight ran (Unix seconds) |
| `state` | `ready`: the update proceeds and carries everything below. `blocked`: it is held until every entry in `conflicts` is resolved or dropped |
| `carried.packages` | `[{name, version}]` installed on the new image at staging, at exactly these versions |
| `carried.removed_from_base` | Base packages the owner removed; they are removed from the new image too |
| `carried.etc` | `[{path, change}]`, with `change` one of `modified`, `added` or `deleted`. Each `modified` file is 3-way merged at staging. A clash keeps the owner's file and puts the new default beside it as `<name>.wc-new` |
| `carried.files`, `carried.var` | Files the owner added outside packages, and package data under `/var/lib`, `/var/opt`, `/var/spool` and `/var/www`. Files only, without their directories |
| `carried.units` | Units whose enablement is carried: the owner's `.wants`/`.requires` links, and the units of carried packages. Each is restored to its previous enabled state and checked at the trial |
| `carried.accounts` | Accounts the owner added, carried with their IDs |
| `carried.add_ons` | Carried on DATA by their own route, never through this report |
| `notes` | `[{item, result}]`: things that need no decision, for example "now ships in the image". A component's row (Tailscale) also has `component: {name, policy, yours, image, outcome}`, with `outcome` one of `kept`, `image` or `removed`; a held package's row says it stays held. Both are in `Architecture-Documentation/unified/tailscale-component.md` |
| `conflicts` | The blockers, as `[{id, kind, code, item, reason, choices}]`. Show `reason` verbatim, and use `code` only for logic and icons. `choices` is `["drop"]`, or `["upload", "drop"]` for the dashboards add-on. A drop is recorded with `wc-userlayer choose` (below), or from the console with `POST /system/user-layer/choices {artifact_sha256, drop: [id, ...]}`, and applies to that update only |
| `dropped` | The conflict IDs the owner has chosen to drop for this update, read from the recorded choices each time the report is printed |
| `unresolved` | The conflict IDs not in `dropped`: what still holds the update. It is derived in one place (`wc_userlayer.resolution`) for preflight, `report` and `choose`, so no client recomputes it. When it is empty and `state` is `blocked`, every blocker was dropped after the last check. Show "Everything is resolved; the update will proceed when it is next staged". `state` changes only when preflight runs again |
| `space` | `needed_bytes` on the new root, `available_bytes` above the floor, `root_free_bytes` of the new image and `floor_bytes` (512 MiB). `root_space` blocks when needed exceeds available |

**Recording a drop from the phone** ("update anyway" for one item):

```
sudo -n /usr/local/sbin/wc-userlayer choose --artifact <artifact_sha256> --drop <id> [--drop <id> ...] [--keep <id> ...]
```

- `--drop` adds the conflict to the update's drop list. `--keep` takes it out again, which undoes the drop. Both may be repeated and mixed, and at least one is required.
- The command runs the same `wc_userlayer.choose` as the console's POST, with the complete resulting list. Both refuse:
  - an `--artifact` other than the current report's `artifact_sha256`, or no report at all;
  - an id that is not one of that report's `conflicts`;
  - a conflict whose `choices` lacks `"drop"`.
- A refusal exits non-zero, prints one line on stderr, prints nothing on stdout, and records nothing.
- On success it prints the report in exactly `wc-userlayer report`'s shape, with `dropped` and `unresolved` updated.
- `state` and the rest of the report stay what the last preflight decided, because a choice does not re-run preflight; neither does the POST. The next preflight, which is the one staging runs, applies the choices. The update proceeds when every conflict is dropped or resolved.
- The login may run exactly `wc-userlayer report` and `wc-userlayer choose …`, and no other subcommand (`/etc/sudoers.d/wc-userlayer`, gated by `phone_sudoers`).

Blocker copy. `reason` is this text with the placeholders filled in (`{item}` is the package,
path, account or add-on). `wc_userlayer.COPY` is the only source, and a test fails if this table
and the code differ.

| `code` | `reason` |
| --- | --- |
| `deb_no_space` | {item} cannot be carried: there is not enough space on the data partition for its package file |
| `deb_unavailable` | {item} cannot be carried: its exact version is neither saved on this sensor nor downloadable |
| `package_unresolvable` | {item} cannot be installed on the new image: {detail} |
| `packages_unresolvable` | {item} cannot be installed together on the new image: {detail} |
| `removal_cascade` | removing {item} from the new image would also remove {detail} |
| `file_collision` | your file {item} and the new image both provide this path |
| `account_id_changed` | the new image defines {item} with a different ID ({theirs}, yours is {yours}) |
| `account_id_taken` | ID {yours} of {item} belongs to {theirs} in the new image; files owned by that ID would change owner |
| `root_space` | your packages and files need {needed} MiB on the new root, but only {available} MiB is free above the 512 MiB floor |
| `dashboards_addon` | the dashboards were removed from the base image and the add-on could not be downloaded. Upload the add-on file in the console, or choose to update with dashboards off until it is installed |
| `cockpit_retired` | Cockpit is no longer part of the image and could not be kept: {detail} |
| `boot_config_conflict` | your edits to {item} conflict with changes in the new image ({detail}) |

`cockpit_retired`'s `{detail}` is one of "its package files are neither saved on this sensor nor
downloadable", "there is not enough space on the data partition for its package files", or "it
cannot be installed on the new image: " followed by APT's reason. When Cockpit is carried, the
report's `notes` holds `{item: "Cockpit", result: "Cockpit is no longer part of the image; kept
because you turned it on."}`.

The `kind` values are `cache`, `package`, `removal`, `file`, `account`, `space`, `addon`, `retired` and `boot`.
`account_id_taken` is the UID collision. The two ID ranges are disjoint on images from 2.1.36:
- image accounts are allocated from 900 to 999 at build time;
- every allocator an owner reaches on the sensor stops at 899 (`image_accounts`):
  - `useradd -r`, through `SYS_UID_MAX`/`SYS_GID_MAX 899` in `login.defs`;
  - `adduser --system`, through `LAST_SYSTEM_UID`/`LAST_SYSTEM_GID=899`;
  - `systemd-sysusers`. Debian 13's sysusers ignores `login.defs`, so a range file (`r - 100-899`) caps it, and a diverted wrapper adds that
    file to the single-file calls that package postinsts make.

Two cases remain, and `uid-collision.json` pins both:
- an account made on an earlier release, where `useradd -r` and sysusers still counted down from
  999, meets a later image's own account at the same ID (`account_id_taken`);
- a later image ships, in its base, a package the owner had installed, so it defines the same
  account at its own ID (`account_id_changed`).

Neither is remapped.

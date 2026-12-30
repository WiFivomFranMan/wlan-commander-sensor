# RADIUS: servers, users, certificates, tests
Everything is under **RADIUS** in the sensor's web page: Overview, Users & NAS, Certificates & Profiles, Tests, Reports, Advanced.
This is our own tool. It is not a product or an official test of the WBA; names of standards only say what a test looks at.

| Server | What it can do here |
|---|---|
| **FreeRADIUS** | users with PAP, PEAP, TTLS and TLS, NAS clients, VLAN and other reply attributes, certificates, RadSec, proxy to another server, configuration editor, logs |
| **CfreeRADIUS** | PAP users and NAS clients, accounting, disconnect. No Enterprise logins (EAP) |

Only one server runs at a time. Starting one stops the other.

## First use
1. Set the sensor up and check that its time is right. Choose **FreeRADIUS** in Overview.
2. Add your NAS addresses and users. There are no demo users, and no network is allowed by default.
3. Make a test CA in Certificates & Profiles, with the server name your clients will check. For TLS, make one certificate per user.
   These certificates have nothing to do with the sensor's own web certificate.
4. Turn on EAP in Advanced, save, start FreeRADIUS. Every change is checked with `freeradius -Cx` first. If the check or the start
   fails, the old files come back.
5. Export a profile for a client, or run a test. Reports appear under Results.

## Certificates and profiles
- A new CA makes all its certificates invalid: make them again.
- You can import a certificate that your CA signed directly, with its private key as PEM without a password. Chains with an
  intermediate CA and revocation lists don't work.
- Private keys stay readable for root only. FreeRADIUS can read just the ones it needs.
- iPhone and Mac get a `.mobileconfig`. Windows gets a package with the Wi-Fi profile and a guide; for PEAP and TTLS the password is
  typed on the PC. Android gets the certificates and a guide, not a profile. TTLS-GTC is refused for Apple and Windows.
- Passpoint fields only go into the profile. They don't make the sensor a roaming partner.
- RadSec clients need a certificate of your CA and an entry as NAS. For an upstream server, enter the name in its certificate.

**Not tried:** profiles on every client system, RadSec with servers of others, a real access point. Try yours.

## Tests
- **A capture you upload:** `.pcap` or `.pcapng`, up to 50 MB, with RADIUS over UDP, TCP or RadSec. Give the shared secret to check signatures,
  or a TLS key log to decrypt. Both are deleted after the run and never stand in a report or on a command line.
- **Live:** 1 second to 24 hours, up to 50 MB. Tests as client or access point need a free radio.
- **Results** are passed, failed, not evaluated or error. If something is missing, a test is never "passed". Encrypted traffic without
  keys stays "not evaluated".
- Two sets of rules look at a capture. The first gives the result; the 32 older checks are shown beside it as extra hints.
- After a crash or restart, changed radio and bridge settings are put back before the next test starts.

To measure data volume, run the other end on a computer in the lab and enter its address in Tests:

```sh
wc-radius-transfer-server --bind 192.0.2.20 --port 19999 --seconds 1800 --connections 2
```

It moves up to 10 GB per direction and ends by itself after at most 24 hours.

## API, AI and command line
- All paths start with `/api/v2/commander/radius`. A key needs its own RADIUS permissions: `radius:read`, `radius:write`, `radius:control`,
  `radius:test`, `radius:secrets`. Raw configuration can only be edited in the owner's browser.
- [An AI](../tools/sensor-mcp/README.md) sees only the tools its key allows. Private keys and profiles are never in its answers; it gets a link that works for ten
  minutes, for the same key only.
- On the sensor: `wc-radius analyze`, `wc-radius certs`, `wc-radius capture`. `analyze` ends with 0 good, 1 not good, 2 error, 3 can't say. Give secrets
  as files: `--shared-secret-file`, `--tls-keylog`.

Tests of this code: `tests/unified-radius.py`, `tests/test_radius_retention.py`, `tests/test_radius_log_redaction.py`.
The programs that analyse packets are finished files from another project and not in this repository.

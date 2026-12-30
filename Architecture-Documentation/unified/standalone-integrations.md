# API keys, own certificates and MQTT
Scripts and other programs can use the sensor over its local API. This needs no app, no account and no internet.

## API keys
Sign in to the web page, open **Integrations**, and make one key per script. It is shown once; the sensor keeps only its SHA-256 hash. A key ends
after 1 to 365 days (90 if you don't choose), and you can remove it at any time.

| Permission | What it allows |
|---|---|
| `health:read` | state of the sensor, its radios and jobs |
| `results:read` | lists of results. They can name networks and test targets: not for the public |
| `artifacts:read` | download the files of results |
| `scan:run`, `capture:run` | Wi-Fi scans and captures on the interfaces you allow |
| `network:run` | ping, trace and DNS to the networks you allow |
| `radius:*` | see [RADIUS](../radius-toolkit.md) |

**What a key can't do:** change passwords, certificates, MQTT, network modes, firmware, or the settings of the web page. Permissions are checked on every
request, also inside your own network. `tests/test_api_access.py` lists who may call each path, and fails when a new one is missing.

**Limits**
- A test runs 1 to 900 seconds. Radio tests need 300 MB of free space. A file can have 256 MB; a capture keeps four files of 64 MB each.
- DNS answers must lie in the allowed networks. Ping and trace use the address that was checked, not the name again. Loopback,
  link-local and multicast addresses are refused.
- A key sees and stops only its own jobs. If you remove it, its jobs stop.
- Up to 32 jobs can wait. A job that was running during a restart becomes "interrupted" and is never started again by itself.

## Example
The description of the API is at `/api/v2/commander/openapi.json`. Every release also has it as a signed file, beside the list of AI tools
and the MQTT format (`-openapi.json`, `-mcp-tools.json`, `-mqtt-schema.json`). Keep the key in a protected file, not in your shell history.

```sh
export WC_SENSOR_URL=https://sensor.lab.example
curl --cacert lab-ca.pem "$WC_SENSOR_URL/api/v2/commander/console" \
  -H "Authorization: Bearer $WC_SENSOR_TOKEN"

curl --cacert lab-ca.pem "$WC_SENSOR_URL/api/v2/commander/integrations/jobs" \
  -H "Authorization: Bearer $WC_SENSOR_TOKEN" -H 'Content-Type: application/json' \
  -d '{"request_id":"lab-scan-001","kind":"scanner","interface":"wlan1","seconds":30}'
```

The answer is 202 with the number of the job. `GET /integrations/jobs/{id}` shows how it goes, `DELETE` stops it. If you have to ask again, use the
same `request_id`: you get the same job, not a second one.

## The sensor's certificate
Every sensor makes its own certificate at the first start, so a browser warns once. Compare its fingerprint while the sensor hangs on your cable.

**A certificate from your own CA:** in **Security**, enter the names of the sensor and make a request (CSR). The private key never leaves the sensor. Let your
CA sign the request, then import the certificate and the CA. The sensor checks key, names, dates and chain. If the web server doesn't
start with it, the old certificate comes back. Your clients need the CA too, and must use a name that is in the certificate.

**By itself (ACME):** enter the address of your CA's ACME service, the sensor's names, and the CA. The CA must be able to reach the sensor on
port 80; nothing but the ACME answer is served there. Renewal starts when a third of the lifetime is left, but not earlier than seven days before
the end. The time on the sensor must be right. Problems: **Security**, or `journalctl -u wc-certificates.service`. The old certificate
stays until a new one works.

A client that knows the sensor by its fingerprint stops after a new certificate. Check the new one before you change the client. There is no way
around the check, no hosted CA and no revocation list. A trusted certificate gives no rights: those come from the key.

## MQTT
Enter a broker with TLS in **Integrations**. For a private broker give its CA, and a client certificate if it wants one. The name is always checked. The API never shows
saved passwords.

| Topic under `wlancommander/devices/<device-id>` | When |
|---|---|
| `/health` | every 30 seconds, QoS 0: space, memory, load, CPU |
| `/jobs` | when a job starts, runs or ends, QoS 1 |
| `/availability` | online or offline, QoS 1, retained |

Nothing in it names a network, a client, the sensor's name or its serial number. With QoS 1 a message can come twice: use its event id to notice. Job messages wait on the
sensor while the broker is away, up to 16 MB or 24 hours. Give the sensor the right to publish on its own topics only. It never listens to MQTT.

## AI and results
- [An AI on your computer](../../tools/sensor-mcp/README.md) can use the API with a key. The sensor offers no such access to the internet.
- **Results:** choose runs and download them as one ZIP, up to 100 runs and 512 MB, with a list and checksums.

## The WLAN Pi API on port 31415 stays open to the network
`wlanpi-core` answers on port 31415 from every network, over plain HTTP, as on a WLAN Pi. **Do not close it:** apps of others that work with the WLAN Pi use it. A test
holds the address and port.

Every path but the front page asks for a token. The capture socket `/api/v1/streaming/capture` takes it in either of two ways, before any command:

- `Authorization: Bearer <token>` in the request. A wrong one is refused with close code 1008.
- `{"command": "auth", "token": "<token>"}` as the first message, within 10 seconds, as `wlanpi-core` itself asks for since its version 2.1.13. Answers: `AUTH_OK`,
  or an error and close code 4401.

Tests: `tests/unified-standalone.py`, `tests/test_api_access.py`, `tests/test_exports_hold_no_secrets.py`.

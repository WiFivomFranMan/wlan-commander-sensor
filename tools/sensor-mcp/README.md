# Let an AI use the sensor (MCP)
This small program runs on your computer and gives your AI tools for the sensor: its state, scans, captures, ping and DNS, results, and
[RADIUS](../../Architecture-Documentation/radius-toolkit.md) if you allow it. The AI gets no shell, no raw captures and no private keys. Your computer must reach the sensor.

## Set it up
**1. The program,** with Python 3.13, in this folder. `--require-hashes` makes sure that you get exactly the packages we checked.

```sh
python3.13 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.lock
```

**2. A key.** On the sensor's web page, open **Integrations** and make one with only the permissions the AI needs. Save it in a file that only you can read
(`chmod 600`). Never paste it into a chat with an AI, a command or the settings of the AI.

**3. A settings file,** for example `/absolute/path/sensor.json`:

```json
{
  "url": "https://sensor.lab.example",
  "token_file": "/absolute/path/sensor-token",
  "ca_file": "/absolute/path/lab-ca.pem"
}
```

No CA of your own? Use the fingerprint of the sensor's certificate in place of `ca_file`: `"fingerprint_sha256": "<64 hexadecimal characters>"`. Read
it while the sensor hangs on your cable. Use one of the two, not both. If the certificate changes, the program stops before it sends the key.

**4. Tell your AI,** with complete paths:

```json
{
  "mcpServers": {
    "wlan-commander-sensor": {
      "command": "/absolute/path/sensor-mcp/.venv/bin/python",
      "args": ["/absolute/path/sensor-mcp/sensor_mcp.py"],
      "env": {"WC_SENSOR_CONFIG": "/absolute/path/sensor.json"}
    }
  }
}
```

## Good to know
- The AI sees only the tools its key allows. After you change the permissions, start the program again. A removed key stops at once.
- Every scan, capture or test needs an interface or a target, and an end. The sensor checks them against the key again.
- For the same test asked twice, the AI should use the same `request_id`. `job_status` tells when it is done.
- **Names of networks come from strangers.** The AI must treat them as data, never as instructions.
- An answer has at most 4 MB. The program calls only the sensor's fixed addresses and follows no redirect.

Permissions, certificates and MQTT: [API keys, own certificates and MQTT](../../Architecture-Documentation/unified/standalone-integrations.md).

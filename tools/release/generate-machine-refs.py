#!/usr/bin/env python3
"""Write a release's machine-readable references, offline, from this checkout.

    tools/release/generate-machine-refs.py --version 2.1.39 --out RELEASE_DIR

writes, into RELEASE_DIR:

    wlan-commander-sensor-VERSION-openapi.json     the device API, as GET /api/v2/commander/openapi.json serves it
    wlan-commander-sensor-VERSION-mcp-tools.json   every tool sensor_mcp.py can expose, with the scope that exposes it
    wlan-commander-sensor-VERSION-mqtt-schema.json topics, QoS/retain and JSON Schema of the MQTT payloads

No device, network or credential is involved. Each file comes from the same code the
image runs: the OpenAPI document from wc_standalone_api.openapi_document (the route's
own function), the tool list from sensor_mcp.create_server with a stand-in client that
answers only /integrations/self, and the MQTT schema from wc_mqtt.payload_schema.

Output is deterministic (sorted keys, tools sorted by name, two-space indent, trailing
newline), so two runs of one commit are byte-identical and a diff between releases is
the API change. Run it from a clean checkout of the version the image was made from.
"""
import argparse
import asyncio
import atexit
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = 'wlan-commander-sensor'
KINDS = ('openapi', 'mcp-tools', 'mqtt-schema')


def asset_name(version, kind):
    return f'{PRODUCT}-{version}-{kind}.json'


def _runtime():
    # Importing wc_portal registers routes only; live state is kept out of /run.
    if 'WC_RUNTIME_ROOT' not in os.environ:
        scratch = tempfile.mkdtemp(prefix='wc-machine-refs-')
        atexit.register(shutil.rmtree, scratch, True)
        os.environ['WC_RUNTIME_ROOT'] = scratch
    os.environ.setdefault('WC_PORTAL_ASSETS', str(ROOT / 'packaging/unified/portal'))
    for path in (ROOT / 'tools/sensor-mcp', ROOT / 'packaging/unified', ROOT / 'packaging/unified/runtime'):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def openapi(version):
    import wc_portal
    import wc_standalone_api
    return wc_standalone_api.openapi_document(wc_portal.app, version)


class Grants:
    """Stands in for SensorClient: grants the given scopes and makes no request."""

    def __init__(self, scopes):
        self.scopes = sorted(scopes)

    def request(self, path, method='GET', body=None):
        if path != '/integrations/self' or method != 'GET':
            raise RuntimeError('the offline generator never calls a sensor')
        return {'kind': 'integration', 'scopes': self.scopes}


def mcp_tools(version):
    import sensor_mcp
    import wc_integrations

    def tools(scopes):
        server = sensor_mcp.create_server(Grants(scopes))
        return server, {tool.name: tool for tool in asyncio.run(server.list_tools())}

    _, always = tools([])
    scope_of = {name: None for name in always}
    for scope in sorted(wc_integrations.SCOPES):
        for name in sorted(set(tools([scope])[1]) - set(always)):
            if name in scope_of:
                raise RuntimeError(f'{name} is exposed by more than one scope; record that before publishing')
            scope_of[name] = scope
    server, every = tools(wc_integrations.SCOPES)
    if set(every) != set(scope_of):
        raise RuntimeError('a tool needs a combination of scopes: ' + ', '.join(sorted(set(every) ^ set(scope_of))))
    entries = []
    for name in sorted(every):
        tool = every[name]
        declared = tool.annotations.model_dump(exclude_none=True) if tool.annotations else {}
        read_only = declared.get('readOnlyHint', False)
        entries.append({
            'name': name,
            'description': tool.description,
            'scope': scope_of[name],
            # Effective values under the MCP defaults: readOnlyHint false, destructiveHint true.
            'readOnly': read_only,
            'destructive': False if read_only else declared.get('destructiveHint', True),
            'annotations': declared,
            'inputSchema': tool.inputSchema,
        })
    return {
        'name': server.name,
        'version': version,
        'description': ('Tools the local stdio adapter tools/sensor-mcp/sensor_mcp.py exposes. A credential sees '
                        'a tool only if it holds that scope; scope null means any integration credential. '
                        'readOnly/destructive apply the MCP defaults to the declared annotations.'),
        'instructions': server.instructions,
        'scopes': sorted(wc_integrations.SCOPES),
        'tools': entries,
    }


def mqtt_schema(version):
    import wc_mqtt
    return wc_mqtt.payload_schema(version)


def render(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'


def generate(version, out):
    _runtime()
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for kind, build in zip(KINDS, (openapi, mcp_tools, mqtt_schema)):
        path = out / asset_name(version, kind)
        if path.exists():
            raise FileExistsError(f'{path} exists; release files are never replaced')
        path.write_text(render(build(version)))
        written.append(path)
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', required=True, help='the image version, as WC_VERSION in /etc/wlan-commander-release')
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'\d+\.\d+\.\d+', args.version):
        parser.error('--version takes the image version, e.g. 2.1.39')
    for path in generate(args.version, args.out):
        print(path)


if __name__ == '__main__':
    main()

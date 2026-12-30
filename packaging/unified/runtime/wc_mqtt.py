"""Opt-in TLS-only MQTT publisher. No subscriptions or remote commands."""
import json
from pathlib import Path
import re
import secrets
import ssl
import threading
import time

import wc_integrations as store
from wc_identity import atomic

MAX_BYTES = 16 * 1024 * 1024
MAX_AGE = 86400
TOPIC_PREFIX = 'wlancommander/devices/'
JOB_STATES = ('queued', 'running', 'completed', 'failed', 'cancelled', 'interrupted')


def directory():
    return store.ROOT / 'mqtt'


# The publisher's liveness heartbeat is rewritten every 2 s; it is runtime
# state, so it lives in RAM. On DATA its fsync and rename were the largest
# steady writer. Absent after a stop or reboot, which
# status() already reports as unavailable once enabled.
STATUS = Path('/run/wc-mqtt/status.json')


def config():
    path = directory() / 'config.json'
    return json.loads(path.read_text()) if path.is_file() else {'enabled': False}


def device_id():
    import fcntl
    directory().mkdir(mode=0o700, parents=True, exist_ok=True)
    # 'a' takes the lock without truncating, so no inode update per call.
    with (directory() / 'identity.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory() / 'device-id'
        if not path.exists():
            atomic(path, secrets.token_hex(16))
        return path.read_text().strip()


def topic():
    return TOPIC_PREFIX + device_id()


def configure(value):
    value = dict(value)
    if type(value.get('enabled')) is not bool:
        raise ValueError('Choose whether publishing is enabled')
    host = value.get('host', '')
    if value['enabled'] and (not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', host)):
        raise ValueError('Enter the TLS broker hostname or IP address')
    if type(value.get('port', 8883)) is not int or not 1 <= value.get('port', 8883) <= 65535:
        raise ValueError('Invalid broker port')
    old = config()
    for key in ('password', 'ca_pem', 'client_cert_pem', 'client_key_pem'):
        if value.get(key) is None:
            value[key] = old.get(key, '')
    if bool(value.get('client_cert_pem')) != bool(value.get('client_key_pem')):
        raise ValueError('Provide both the client certificate and its private key')
    if value['enabled']:
        # Validate uploaded PEMs and key pairing before saving or connecting.
        context(value, temporary=True)
    atomic(directory() / 'config.json', json.dumps(value, allow_nan=False))
    store.audit('owner', 'mqtt.configure', '', 'enabled' if value['enabled'] else 'disabled')
    return status()


def context(value, temporary=False):
    import tempfile
    from contextlib import ExitStack
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        ctx = ssl.create_default_context()
        if value.get('ca_pem'):
            ctx = ssl.create_default_context(cadata=value['ca_pem'])
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if value.get('client_cert_pem'):
            cert, key = scratch / 'client.pem', scratch / 'key.pem'
            atomic(cert, value['client_cert_pem'])
            atomic(key, value['client_key_pem'])
            ctx.load_cert_chain(cert, key)
        return ctx


def enqueue(event):
    if not config().get('enabled'):
        return
    if set(event) != {'job_id', 'state'} or not re.fullmatch(r'[0-9a-f]{32}', event['job_id']) or event['state'] not in JOB_STATES:
        raise ValueError('Invalid publishing event')
    body = json.dumps({'schema': 1, 'event_id': secrets.token_hex(16), 'time': time.time(), **event}, separators=(',', ':'))
    with store.database() as db:
        db.execute('INSERT INTO mqtt_events(created,body) VALUES (?,?)', (time.time(), body))
        prune(db)


def notify(event):
    """Telemetry cannot turn a successful test/control operation into failure."""
    import sqlite3
    try:
        enqueue(event)
    except (OSError, ValueError, sqlite3.Error):
        import logging
        logging.getLogger(__name__).error('Could not queue MQTT job event; inspect publisher storage')


def prune(db):
    db.execute('DELETE FROM mqtt_events WHERE created < ?', (time.time() - MAX_AGE,))
    size = db.execute('SELECT COALESCE(SUM(LENGTH(body)),0) FROM mqtt_events').fetchone()[0]
    while size > MAX_BYTES:
        row = db.execute('SELECT id,LENGTH(body) FROM mqtt_events ORDER BY id LIMIT 1').fetchone()
        db.execute('DELETE FROM mqtt_events WHERE id=?', (row[0],))
        size -= row[1]


def queued():
    with store.database() as db:
        prune(db)
        return [dict(row) for row in db.execute('SELECT * FROM mqtt_events ORDER BY id LIMIT 20')]


def status():
    value = config()
    safe = {key: value.get(key) for key in ('enabled', 'host', 'port', 'username')}
    safe.update({key + '_set': bool(value.get(key)) for key in ('password', 'ca_pem', 'client_cert_pem')})
    safe['topic'] = topic()
    state_path = STATUS
    observed = json.loads(state_path.read_text()) if state_path.is_file() else {'state': 'disabled'}
    safe['publisher'] = ({'state': 'disabled'} if not value.get('enabled') else
                         observed if time.time() - observed.get('time', 0) < 45 else {'state': 'unavailable'})
    with store.database() as db:
        row = db.execute('SELECT COUNT(*),COALESCE(SUM(LENGTH(body)),0) FROM mqtt_events').fetchone()
        safe['queue'] = {'events': row[0], 'bytes': row[1], 'max_bytes': MAX_BYTES, 'max_age_seconds': MAX_AGE}
    return safe


def safe_health():
    import wc_console
    value = wc_console.snapshot()
    thermal = value.get('thermal_monitor') or {}
    return {'schema': 1, 'time': time.time(), 'disk': value.get('disk'),
            'memory': value.get('memory'), 'load': value.get('load'),
            'cpu_usage_percent': None if thermal.get('stale') else thermal.get('cpu_usage_percent')}


def payload_schema(version):
    """JSON Schema for what run() publishes, released as ...-mqtt-schema.json.

    Change it with safe_health(), enqueue() or run(): tests/unified-machine-refs.py
    validates real payloads from those functions against it.
    """
    hex32 = {'type': 'string', 'pattern': '^[0-9a-f]{32}$'}
    count = {'type': 'integer', 'minimum': 0}
    nullable = lambda schema: {'oneOf': [{'type': 'null'}, schema]}
    base = TOPIC_PREFIX + '{device_id}'
    return {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        'title': 'WLAN Commander sensor MQTT payloads',
        'description': ('Opt-in, TLS-only, publish-only: the sensor subscribes to nothing and accepts no commands. '
                        '{device_id} is a random 32-hex identifier kept on DATA, not a hardware serial. '
                        'Each topic names its payload under $defs.'),
        'version': version,
        'x-topics': [
            {'topic': base + '/availability', 'qos': 1, 'retain': True, 'payload': '#/$defs/availability',
             'description': "Raw UTF-8 text, not JSON. 'online' on connect; 'offline' on clean stop, reconfiguration "
                            'or as the broker-held last will.'},
            {'topic': base + '/health', 'qos': 0, 'retain': False, 'payload': '#/$defs/health',
             'description': 'JSON, at most every 30 s while connected. Not queued while disconnected.'},
            {'topic': base + '/jobs', 'qos': 1, 'retain': False, 'payload': '#/$defs/jobs',
             'description': 'JSON job state changes, queued on the sensor (24 h, 16 MiB) until the broker acknowledges them. '
                            'Deduplicate on event_id.'},
        ],
        '$defs': {
            'availability': {'type': 'string', 'enum': ['online', 'offline']},
            'health': {
                'type': 'object', 'additionalProperties': False,
                'required': ['schema', 'time', 'disk', 'memory', 'load', 'cpu_usage_percent'],
                'properties': {
                    'schema': {'const': 1},
                    'time': {'type': 'number', 'description': 'Sensor clock, Unix seconds'},
                    'disk': nullable({'type': 'object', 'additionalProperties': False, 'required': ['total', 'free'],
                                      'description': 'DATA partition, bytes',
                                      'properties': {'total': count, 'free': count}}),
                    'memory': nullable({'type': 'object', 'additionalProperties': False,
                                        'description': '/proc/meminfo, bytes',
                                        'properties': {'MemTotal': count, 'MemAvailable': count}}),
                    'load': nullable({'type': 'array', 'items': {'type': 'number', 'minimum': 0},
                                      'minItems': 3, 'maxItems': 3, 'description': '1, 5 and 15 minute load averages'}),
                    'cpu_usage_percent': nullable({'type': 'number', 'minimum': 0, 'maximum': 100,
                                                   'description': 'null when the thermal monitor is absent or stale'}),
                },
            },
            'jobs': {
                'type': 'object', 'additionalProperties': False,
                'required': ['schema', 'event_id', 'time', 'job_id', 'state'],
                'properties': {
                    'schema': {'const': 1},
                    'event_id': hex32,
                    'time': {'type': 'number', 'description': 'Sensor clock when queued, Unix seconds'},
                    'job_id': hex32,
                    'state': {'enum': list(JOB_STATES)},
                },
            },
        },
    }


def make_client(value, connected):
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='wc-' + device_id(), protocol=mqtt.MQTTv311)
    client.connect_timeout = 10
    client.max_queued_messages_set(32)
    client.tls_set_context(context(value))
    if value.get('username'):
        client.username_pw_set(value['username'], value.get('password') or None)
    client.will_set(topic() + '/availability', 'offline', qos=1, retain=True)
    def on_connect(client, userdata, flags, reason, properties):
        if reason == 0:
            connected.set()
            client.publish(topic() + '/availability', 'online', qos=1, retain=True)
    def on_disconnect(client, userdata, flags, reason, properties):
        connected.clear()
    client.on_connect, client.on_disconnect = on_connect, on_disconnect
    client.reconnect_delay_set(1, 30)
    return client


def run():
    import signal
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    client, signature, last_health = None, None, 0
    connected = threading.Event()
    # Earlier releases kept the heartbeat on DATA; nothing reads that copy.
    (directory() / 'status.json').unlink(missing_ok=True)
    try:
        while not stopping.is_set():
            value = config()
            import wc_time
            clock = wc_time.snapshot()
            ready = clock.get('certificate_ready') is True
            serialized = json.dumps([value, ready], sort_keys=True)
            if serialized != signature:
                if client:
                    client.publish(topic() + '/availability', 'offline', qos=1, retain=True)
                    client.disconnect()
                    client.loop_stop()
                connected.clear()
                client, signature = None, serialized
                if value.get('enabled') and ready:
                    try:
                        client = make_client(value, connected)
                        client.connect_async(value['host'], value.get('port', 8883), keepalive=30)
                        client.loop_start()
                    except (ValueError, OSError):
                        signature = None  # retry; never relax TLS verification
            state = ('disabled' if not value.get('enabled') else 'waiting_for_time' if not ready else
                     'connected' if connected.is_set() else 'connecting')
            atomic(STATUS, json.dumps({'state': state, 'time': time.time(),
                    'reason': clock.get('reason') if not ready else None}))
            if client and connected.is_set():
                if time.monotonic() - last_health >= 30:
                    client.publish(topic() + '/health', json.dumps(safe_health(), allow_nan=False), qos=0, retain=False)
                    last_health = time.monotonic()
                for event in queued():
                    info = client.publish(topic() + '/jobs', event['body'], qos=1, retain=False)
                    try:
                        info.wait_for_publish(timeout=5)
                        if not info.is_published():
                            break
                        with store.database() as db:
                            db.execute('DELETE FROM mqtt_events WHERE id=?', (event['id'],))
                    except (RuntimeError, ValueError):
                        break
            stopping.wait(2)
    finally:
        if client:
            client.publish(topic() + '/availability', 'offline', qos=1, retain=True)
            client.disconnect()
            client.loop_stop()


if __name__ == '__main__':
    run()

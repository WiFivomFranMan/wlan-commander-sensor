"""Pinned native radcheck diagnostics, isolated per capture and per caller.

Uses the real RC6 fact model and rulepack, including its TCP/TLS transport.
Credentials go in a mode-0600 private Wireshark configuration, never argv.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

VERSION = '1.0.0-rc6'
COMMIT = 'f36346088ad4ff6e8bd0d78f14984a11cd4df081'
RULES = Path('/usr/share/doc/wc-radius-toolkit/native-rules.json')
LIMIT = 32*1024*1024


def catalog():
    if RULES.is_file():
        return json.loads(RULES.read_text())
    # Source-tree developer runs; installed images always use the installed inventory.
    source = Path(__file__).resolve().parents[1] / 'radius-worker/radcheck/native-rules.json'
    return json.loads(source.read_text()) if source.is_file() else []


def tshark():
    return '/usr/bin/tshark' if Path('/usr/bin/tshark').is_file() else shutil.which('tshark')


def available():
    binary = tshark()
    if not binary:
        return False
    try:
        plugins = subprocess.run([binary, '-G', 'plugins'], capture_output=True, text=True, timeout=10)
        return plugins.returncode == 0 and any('radcheck.' in line and VERSION in line for line in plugins.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        return False


def analyze(capture, ports=(), private=None, cancelled=lambda:False, timeout=120):
    binary = tshark()
    if not binary:
        raise ValueError('Native RADIUS diagnostics require tshark and the matching radcheck plugin')
    private = private or {}
    with tempfile.TemporaryDirectory(prefix='wc-radcheck-') as temp:
        root = Path(temp); output = root/'report.json'
        preferences = ['radcheck.stream_transport: TRUE']
        if private.get('tls_keylog'):
            keylog = root/'tls.keys'; keylog.write_text(private['tls_keylog']); keylog.chmod(0o600)
            preferences.append('tls.keylog_file: '+str(keylog))
        if private.get('shared_secret'):
            secret = private['shared_secret']
            if any(ord(c) < 32 for c in secret):
                raise ValueError('Invalid shared secret')
            preferences += ['radius.shared_secret: '+secret, 'radius.validate_authenticator: TRUE']
        config = root/'preferences'; config.write_text('\n'.join(preferences)+'\n'); config.chmod(0o600)
        env = os.environ.copy()
        env.update(WIRESHARK_CONFIG_DIR=str(root), RADCHECK_REPORT=str(output), RADCHECK_REPORT_FORMAT='json')
        # Wireshark 4.4's quiet dissection prunes protocol ancestry needed to
        # associate outer EAP headers with their RADIUS PDU. Request the full
        # tree on every supported ABI; verbose text is discarded, not stored.
        command = [binary, '-n', '-r', str(capture), '-V', '-q']
        for port in ports:
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError('Invalid RADIUS port')
            command += ['-d', 'udp.port=='+str(port)+',radius']
        if Path('/usr/bin/prlimit').is_file():
            command = ['/usr/bin/prlimit','--as=536870912','--cpu=120','--fsize=67108864','--',*command]
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=errors, env=env, start_new_session=True)
            deadline = time.monotonic()+timeout
            try:
                while process.poll() is None:
                    if cancelled():
                        raise InterruptedError('RADIUS diagnostics cancelled')
                    if time.monotonic()>deadline or (output.exists() and output.stat().st_size>LIMIT) or os.fstat(errors.fileno()).st_size>LIMIT:
                        raise ValueError('Native RADIUS diagnostics exceeded time/output limits')
                    time.sleep(.05)
                if process.returncode or not output.is_file() or output.stat().st_size>LIMIT:
                    raise ValueError('Native RADIUS diagnostics unavailable; install the matching toolkit image')
                result = json.loads(output.read_text())
                if result.get('generator',{}).get('plugin') != VERSION or result.get('summary',{}).get('rules_total') != 36:
                    raise ValueError('Native diagnostic version mismatch; rebuild the toolkit image')
                by_id={r['id']:r for r in catalog()}
                for rule in result['rules']:
                    rule['remediation']=by_id.get(rule['id'],{}).get('remediation','')
                result['source_commit'] = COMMIT
                return result
            finally:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=3)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL); process.wait(timeout=3)


def findings(result):
    """Preserve native evidence verbatim alongside the common finding shape."""
    rows = []
    for rule in result.get('rules', []):
        status = {'PASS':'pass','FAIL':'fail','WARN':'warn','NOT_EVALUATED':'skip'}.get(rule['result'],'skip')
        reason = rule.get('detail') or rule.get('actual') or 'Not observable in this capture'
        rows.append({**rule, 'test_id':rule['id'], 'test_name':rule['title'], 'category':rule['tier'],
                     'outcome': status if status in ('pass','warn') else {status:{'reason':reason}},
                     'references':[c if isinstance(c,str) else ' '.join(str(c.get(k,'')) for k in ('standard','section')) for c in rule.get('citations',[])]})
    return rows

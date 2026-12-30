"""Bounded network checks invoked with argument arrays, never a shell."""
import re
import subprocess

COMMANDS = {
    'ping': ['/usr/bin/ping', '-c', '4', '-W', '2'],
    'trace': ['/usr/bin/traceroute', '-m', '16', '-w', '1', '-q', '1'],
    'dns': ['/usr/bin/dig', '+time=2', '+tries=1', '+noall', '+answer', '+comments'],
}


def run(kind, target):
    if kind not in COMMANDS:
        raise ValueError('unknown diagnostic')
    if not isinstance(target, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', target):
        raise ValueError('enter a hostname or IP address')
    result = subprocess.run([*COMMANDS[kind], target], capture_output=True,
                            text=True, timeout=25, check=False)
    output, answer = result.stdout + result.stderr, {}
    if kind == 'dns':
        # An empty answer means 'no such name' or 'the server could not say'; only the comments tell which.
        status = re.search(r'^;; ->>HEADER<<-.*\bstatus: ([A-Z]+)', output, re.M)
        answer['dns_status'] = status[1] if status else None
        output = '\n'.join(line for line in output.splitlines() if line.strip() and not re.match(r';; (?:->>HEADER|flags|Got answer|ANSWER|OPT)|; (?:EDNS|EDE)', line))
    return {'kind': kind, 'target': target, 'exit_code': result.returncode, 'output': output[:8192], **answer}

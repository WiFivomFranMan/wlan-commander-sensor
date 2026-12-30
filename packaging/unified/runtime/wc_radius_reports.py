"""Commander-branded protocol findings in the shared persistent Results store."""
import csv
import io
import json
from pathlib import Path
import re
import textwrap
import html
import shutil
import subprocess
import tempfile

import wc_results


def save(run_id, directory, result, register=True):
    # Worker paths are implementation details, not evidence identifiers.
    for report in result.get('reports', []):
        if report.get('capture_file') is not None:
            report['capture_file'] = 'capture.pcap'
    (directory / 'report.json').write_text(json.dumps(result, indent=2))
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(['Session', 'Test', 'Name', 'Category', 'Severity', 'Outcome', 'Reason', 'References', 'Detail', 'Evidence origin', 'Source version'])
    lines = ['WLAN Commander RADIUS report', 'Suite: ' + result['suite'],
             'Observable protocol diagnostics; not a certification.', 'Sessions: ' + str(result['sessions_found']), '']
    if result.get('native'):
        native=result['native']
        (directory/'native-report.json').write_text(json.dumps(native,indent=2))
        native_lines=['Native protocol diagnostics: '+native['verdict'],
                      'Source: '+json.dumps(native['generator'],sort_keys=True),
                      'Capture quality: '+json.dumps(native.get('capture_quality',{}),sort_keys=True),
                      'Protocol diagnostics: '+json.dumps(native.get('protocol_diagnostics',{}),sort_keys=True),
                      'Capture profile: '+json.dumps(native.get('capture_profile',{}),sort_keys=True),'']
        native_table=io.StringIO(); csv_native=csv.writer(native_table)
        csv_native.writerow(['Rule','Title','Result','Requirement','Severity','Checked','Expected','Actual','Frames','Detail','Remediation','Citations','Evidence sampled','Frames truncated','Frame scope'])
        for rule in native['rules']:
            row=[rule.get(k,'') for k in ['id','title','result','requirement','severity','checked','expected','actual','frames','detail','remediation','citations','evidence_sample','frames_truncated','frame_scope']]
            csv_native.writerow(["'"+str(v) if str(v).startswith(('=','+','-','@','\t','\r')) else str(v) for v in row])
            native_lines += [rule['result']+' '+rule['id']+' - '+rule['title'],
                             'Requirement: '+rule['requirement']+' / '+rule['severity'],
                             'Checked: '+str(rule.get('checked','')), 'Expected: '+str(rule.get('expected','')),
                             'Actual: '+str(rule.get('actual','')),str(rule.get('detail','')),
                             'Frames: '+str(rule.get('frames',[])),str(rule.get('remediation','')),
                             'Citations: '+json.dumps(rule.get('citations',[])),'']
        (directory/'native-findings.csv').write_text(native_table.getvalue())
        (directory/'native-report.txt').write_text('\n'.join(native_lines))
        (directory/'native-report.html').write_text('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Commander RADIUS diagnostics</title><style>body{font:16px system-ui;max-width:80ch;margin:2em auto;padding:1em}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style><h1>Commander RADIUS diagnostics</h1><pre>'+html.escape('\n'.join(native_lines))+'</pre></html>')
        lines += native_lines+['Supplemental laboratory checks (separate expectations)','']
    if result.get('source'):
        lines += ['Source: ' + json.dumps(result['source'], sort_keys=True), result.get('evidence', ''),
                  'Tester: ' + str(result.get('tester') or 'unspecified'), 'Test date: ' + str(result.get('test_date') or 'unspecified'), '']
    for report in result.get('reports', []):
        lines += ['Session: ' + str(report.get('session_id') or '(authentication)'),
                  'NAS: ' + str(report.get('nas_identifier') or 'unavailable')]
        for finding in report['results']:
            outcome = finding['outcome']
            status = outcome if isinstance(outcome, str) else next(iter(outcome))
            reason = '' if isinstance(outcome, str) else str(next(iter(outcome.values())).get('reason') or next(iter(outcome.values())).get('message') or '')
            refs = '; '.join(finding.get('references', []))
            row = [report.get('session_id') or '', finding['test_id'], finding['test_name'], finding['category'], finding['severity'], status, reason, refs,
                   finding.get('detail',''), json.dumps(finding['evidence_origin'],sort_keys=True) if finding.get('evidence_origin') else '', result.get('source',{}).get('version','')]
            # Captures and custom definitions may contain spreadsheet formulas.
            writer.writerow(["'" + str(v) if str(v).startswith(('=', '+', '-', '@', '\t', '\r')) else v for v in row])
            lines += [status.upper() + ' ' + finding['test_id'] + ' - ' + finding['test_name'], reason or finding.get('detail', ''), refs]
            if finding.get('evidence_origin'):
                lines.append('Evidence origin: ' + json.dumps(finding['evidence_origin'], sort_keys=True))
            lines.append('')
    (directory / 'findings.csv').write_text(table.getvalue())
    (directory / 'report.pdf').write_bytes(pdf(lines))
    if register:
        wc_results.link_directory(run_id, directory, 'radius')
    summary = {'passed': 0, 'failed': 0, 'skipped': 0, 'errors': 0}
    for report in result.get('reports', []):
        for key in summary:
            summary[key] += report['summary'].get(key, 0)
    saved={'suite': result['suite'], 'sessions_found': result['sessions_found'], 'summary': summary}
    if result.get('native'):
        saved.update(diagnostic_verdict=result['native']['verdict'],native_summary=result['native']['summary'],supplemental_summary=summary)
    return saved


def frame(run_id, number):
    if not re.fullmatch(r'[0-9a-f]{32}',run_id) or type(number) is not int or not 1<=number<=2**31-1:
        raise ValueError('Invalid frame selection')
    with wc_results.database() as db:
        row=db.execute("SELECT a.id FROM artifacts a JOIN runs r ON r.id=a.run_id WHERE r.id=? AND r.kind='radius' AND a.name='capture.pcap'",(run_id,)).fetchone()
    if not row:
        raise ValueError('Original capture unavailable')
    import wc_radius_native
    capture,_=wc_results.artifact(row[0]);binary=wc_radius_native.tshark()
    if not binary:
        raise ValueError('Packet inspection requires tshark')
    command=[binary,'-n','-r',str(capture),'-Y','frame.number == '+str(number),'-V']
    if Path('/usr/bin/prlimit').is_file():
        command=['/usr/bin/prlimit','--as=536870912','--cpu=20','--fsize=1048576','--',*command]
    with tempfile.TemporaryFile() as output:
        subprocess.run(command,stdout=output,stderr=subprocess.DEVNULL,check=True,timeout=20)
        output.seek(0);text=output.read(1024*1024).decode(errors='replace')
    return {'frame':number,'output':text or 'Frame was not found in the retained capture'}


def pdf(lines):
    """Bounded, paginated PDF with standard fonts and no external renderer."""
    blocks = []; block = []
    for line in lines:
        if not str(line):
            if block:
                blocks.append([*block, '']); block = []
        else:
            block += textwrap.wrap(str(line), width=95, replace_whitespace=True)
    if block:
        blocks.append(block)
    pages = [[]]
    for block in blocks:
        # Keep an ordinary finding together rather than orphaning its title.
        if len(block) <= 62 and len(pages[-1]) + len(block) > 62:
            pages.append([])
        for row in block:
            if len(pages[-1]) >= 62:
                pages.append([])
            pages[-1].append(row)
    objects = [b'', b'', b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    kids = []
    for i, page in enumerate(pages):
        page_id, stream_id = len(objects)+1, len(objects)+2
        kids.append(str(page_id) + ' 0 R')
        objects.append(('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents ' + str(stream_id) + ' 0 R >>').encode())
        text = ['BT /F1 9 Tf 40 800 Td 12 TL']
        for line in [*page, 'Page ' + str(i+1) + ' / ' + str(len(pages))]:
            encoded = line.encode('cp1252', errors='replace').decode('latin1').replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
            text.append('(' + encoded + ') Tj T*')
        stream = ('\n'.join([*text, 'ET'])).encode('latin1')
        objects.append(b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream')
    objects[0] = b'<< /Type /Catalog /Pages 2 0 R >>'
    objects[1] = ('<< /Type /Pages /Count ' + str(len(pages)) + ' /Kids [' + ' '.join(kids) + '] >>').encode()
    data = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'); offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data)); data.extend(str(i).encode() + b' 0 obj\n' + obj + b'\nendobj\n')
    start = len(data)
    data.extend(('xref\n0 ' + str(len(objects)+1) + '\n0000000000 65535 f \n').encode())
    for offset in offsets[1:]:
        data.extend(f'{offset:010d} 00000 n \n'.encode())
    data.extend(('trailer\n<< /Size ' + str(len(objects)+1) + ' /Root 1 0 R >>\nstartxref\n' + str(start) + '\n%%EOF\n').encode())
    return bytes(data)


def get(run_id, findings_limit=None, findings_offset=0):
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('Invalid report ID')
    if findings_limit is not None and (type(findings_limit) is not int or not 1 <= findings_limit <= 100 or
                                      type(findings_offset) is not int or not 0 <= findings_offset <= 1000000):
        raise ValueError('Invalid findings page')
    with wc_results.database() as db:
        row = db.execute("SELECT metadata,state FROM runs WHERE id=? AND kind='radius'", (run_id,)).fetchone()
        artifacts = [dict(r) for r in db.execute('SELECT id,name,kind FROM artifacts WHERE run_id=?', (run_id,))]
    if not row:
        raise ValueError('RADIUS report not found')
    report_file = next((a for a in artifacts if a['name'] == 'report.json'), None)
    result = None
    if report_file:
        path, _ = wc_results.artifact(report_file['id'])
        if path.stat().st_size > 32 * 1024 * 1024:
            raise ValueError('Report exceeds the output limit')
        result = json.loads(path.read_text())
        if findings_limit is not None:
            total = sum(len(r['results']) for r in result.get('reports', []))
            cursor = 0
            for report in result.get('reports', []):
                length = len(report['results'])
                start = max(0, findings_offset - cursor)
                stop = max(0, findings_offset + findings_limit - cursor)
                report['results'] = report['results'][start:stop]
                cursor += length
            result['reports'] = [r for r in result.get('reports', []) if r['results']]
            result['findings_page'] = {'offset':findings_offset, 'limit':findings_limit, 'total':total}
    return {'id': run_id, 'state': row['state'], 'metadata': json.loads(row['metadata']), 'result': result, 'artifacts': artifacts}


def delete(run_ids):
    if not 1 <= len(run_ids) <= 100 or any(not re.fullmatch(r'[0-9a-f]{32}', i) for i in run_ids):
        raise ValueError('Select 1–100 RADIUS reports')
    # Queued analyses retain their input until the worker has copied it.
    import wc_integrations
    with wc_integrations.database() as jobs:
        active = [json.loads(r[0]).get('artifact_id') for r in jobs.execute("SELECT spec FROM jobs WHERE state IN ('queued','running','cancel_requested')")]
    # Database ownership is authoritative; never accept paths or remove directories.
    with wc_results.database() as db:
        for identifier in set(run_ids):
            row = db.execute('SELECT kind,state FROM runs WHERE id=?', (identifier,)).fetchone()
            if not row or row['kind'] != 'radius' or row['state'] == 'running':
                raise ValueError('Only completed RADIUS reports may be deleted')
        files = [dict(r) for i in set(run_ids) for r in db.execute('SELECT id,path FROM artifacts WHERE run_id=?', (i,))]
        if any(entry['id'] in active for entry in files):
            raise ValueError('A queued or active analysis still uses this capture')
        for entry in files:
            try:
                path, _ = wc_results.artifact(entry['id'])
            except ValueError:
                continue    # the file is gone already; the report must still go
            path.unlink(missing_ok=True)
        for identifier in set(run_ids):
            db.execute('DELETE FROM artifacts WHERE run_id=?', (identifier,))
            db.execute('DELETE FROM runs WHERE id=?', (identifier,))
    return {'deleted': list(dict.fromkeys(run_ids))}

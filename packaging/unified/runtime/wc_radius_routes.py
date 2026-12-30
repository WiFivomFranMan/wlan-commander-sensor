"""Typed RADIUS API shared by browser, touchscreen, native clients and MCP."""
from typing import Literal
import json
import os
from pathlib import Path
import re
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.background import BackgroundTask

import wc_radius
import wc_radius_config
import wc_radius_settings
import wc_radius_pki
import wc_radius_profiles
import wc_radius_analysis
import wc_radius_reports
import wc_results
import wc_automation
import wc_integrations
from wc_identity import atomic


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class RadiusJob(Strict):
    request_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_.:-]+$')
    kind: Literal['radius-live', 'radius-analyze', 'radius-probe', 'radius-metering']
    seconds: int = Field(default=90, ge=1, le=86400, strict=True)
    engine: Literal['freeradius', 'cfreeradius'] = 'freeradius'
    evidence: dict | None = None
    artifact_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    interface: str | None = Field(default=None, max_length=15, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    mode: Literal['passive', 'sta', 'ap'] = 'passive'
    wifi_interface: str | None = Field(default=None, max_length=15, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    ssid: str | None = Field(default=None, max_length=32)
    user: str | None = Field(default=None, max_length=64)
    input_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    target: str | None = Field(default=None, max_length=253)
    packet_type: Literal['auth','acct','status','coa','disconnect'] = 'auth'
    target_port: int = Field(default=1812, ge=1, le=65535, strict=True)
    server_names: list[str] = Field(default_factory=list, max_length=8)
    frequency: int | None = Field(default=None, ge=2000, le=5900, strict=True)
    bridge_interface: str | None = Field(default=None, max_length=15, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    transfer_target: str | None = Field(default=None, max_length=253)
    transfer_port: int = Field(default=19999, ge=1024, le=65535, strict=True)
    transfer_direction: Literal['upload', 'download', 'both'] = 'download'
    transfer_bytes: int = Field(default=10*1024*1024, ge=1, le=10*1024*1024*1024, strict=True)
    transfer_seconds: int = Field(default=900, ge=1, le=86400, strict=True)
    ports: list[int] = Field(default_factory=list, max_length=16)
    categories: list[Literal['auth', 'acct', 'accounting', 'openroaming', 'radsec']] = Field(default_factory=list, max_length=5)

    @model_validator(mode='after')
    def compatible(self):
        if self.kind != 'radius-live' and self.seconds>900:
            raise ValueError('Only live capture supports durations over 900 seconds')
        if self.target and self.kind != 'radius-probe':
            raise ValueError('Remote target is supported only by packet probes')
        if any(type(p) is not int or not 1 <= p <= 65535 for p in self.ports):
            raise ValueError('Invalid capture ports')
        if self.kind == 'radius-metering':
            return self  # no longer offered: the route says so in plain words
        if self.evidence is not None:
            raise ValueError('No test takes this input')
        if self.kind == 'radius-analyze':
            if not self.artifact_id or self.interface or self.wifi_interface or self.transfer_target or self.mode != 'passive':
                raise ValueError('Offline analysis requires a capture artifact without live settings')
        elif self.kind == 'radius-probe':
            if not (self.user or self.target and self.input_id) or self.artifact_id or self.interface or self.wifi_interface or self.transfer_target:
                raise ValueError('Choose a managed local user or a remote target with private packet inputs')
        elif not self.interface or self.artifact_id or self.mode != 'passive' and not self.wifi_interface:
            raise ValueError('Live tests require a capture interface and compatible radio settings')
        return self


class Generate(Strict):
    id: str = Field(max_length=70)
    common_name: str = Field(min_length=1, max_length=64)
    days: int = Field(default=365, ge=1, le=3650, strict=True)
    dns_names: list[str] = Field(default_factory=list, max_length=8)
    ip_addresses: list[str] = Field(default_factory=list, max_length=8)
    algorithm: Literal['ecdsa-p256','ecdsa-p384','rsa-2048','rsa-3072','rsa-4096'] = 'rsa-2048'
    organization: str = Field(default='WLAN Commander', max_length=128)
    replace: bool = Field(default=False, strict=True)


class Regenerate(Strict):
    common_name: str = Field(default='Commander RADIUS Test CA', min_length=1, max_length=64)
    server_name: str = Field(default='radius.test', min_length=1, max_length=253)
    replace: bool = Field(default=False, strict=True)


class Import(Strict):
    id: str = Field(max_length=70)
    cert_pem: str = Field(min_length=1, max_length=65536)
    key_pem: str | None = Field(default=None, max_length=65536)
    replace: bool = Field(default=False, strict=True)


class Export(Strict):
    id: str = Field(max_length=70)
    format: Literal['pem', 'der', 'p12'] = 'pem'
    password: str | None = Field(default=None, min_length=8, max_length=128)


class Passpoint(Strict):
    enabled: bool = False
    operator_name: str = Field(default='', max_length=253)
    domain: str = Field(default='', max_length=253)
    roaming_ois: list[str] = Field(default_factory=list, max_length=16)
    nai_realm: str = Field(default='', max_length=253)
    mcc_mnc: list[str] = Field(default_factory=list, max_length=16)


class Profile(Strict):
    platform: Literal['ios', 'windows', 'android']
    engine: Literal['freeradius', 'cfreeradius'] = 'freeradius'
    ssid: str = Field(min_length=1, max_length=32)
    method: Literal['tls', 'ttls', 'peap'] = 'ttls'
    inner_method: Literal['pap', 'mschapv2', 'gtc'] = 'mschapv2'
    security: Literal['wpa2-enterprise', 'wpa3-enterprise'] = 'wpa2-enterprise'
    linked_user: str | None = Field(default=None, max_length=64)
    username: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=128)
    anonymous_identity: str = Field(default='', max_length=128)
    server_names: list[str] = Field(min_length=1, max_length=8)
    hidden: bool = False
    package_password: str | None = Field(default=None, min_length=8, max_length=128)
    passpoint: Passpoint = Field(default_factory=Passpoint)


class Settings(Strict):
    auth_port: int | None = None
    acct_port: int | None = None
    interim_interval: int | None = None
    eap_enabled: bool | None = None
    default_eap_type: Literal['ttls', 'tls', 'peap'] | None = None
    radsec_enabled: bool | None = None
    radsec_port: int | None = None
    proxy_enabled: bool | None = None
    proxy_host: str | None = Field(default=None, max_length=253)
    proxy_port: int | None = None
    proxy_realm: str | None = Field(default=None, max_length=253)
    proxy_server_name: str | None = Field(default=None, max_length=253)
    proxy_secret: str | None = Field(default=None, max_length=128)
    proxy_use_radsec: bool | None = None


class Custom(Strict):
    yaml: str = Field(min_length=1, max_length=65536)


class Configuration(Strict):
    content: str = Field(max_length=65536)


class Selection(Strict):
    run_ids: list[str] = Field(min_length=1, max_length=100)


class PrivateInput(Strict):
    shared_secret: str | None = Field(default=None, min_length=1, max_length=128)
    tls_keylog: str | None = Field(default=None, max_length=1024*1024)
    attributes: str | None = Field(default=None, max_length=65536)
    username: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=128)
    method: Literal['tls','ttls','peap'] | None = None
    inner_method: Literal['pap','mschapv2','gtc'] | None = None
    ca_pem: str | None = Field(default=None, max_length=65536)


class Restart(Strict):
    debug_level: int | None = Field(default=None, ge=0, le=2, strict=True)


class Preferences(Strict):
    capture_interface: str = Field(default='',max_length=15,pattern=r'^[A-Za-z0-9_.-]*$')
    wifi_interface: str = Field(default='',max_length=15,pattern=r'^[A-Za-z0-9_.-]*$')
    seconds: int = Field(default=90,ge=1,le=86400,strict=True)
    categories: list[Literal['auth','acct','openroaming','radsec']] = Field(default=['auth','acct','openroaming','radsec'],min_length=1,max_length=4)


def _scope(principal, scope):
    if principal['kind'] == 'integration' and scope not in principal['scopes']:
        raise HTTPException(403, 'This operation requires ' + scope)


def export_file(data, name, media_type, principal, scope):
    parent = wc_radius.DATA / 'exports'; parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Prune expired handles; exports never enter generic artifact/MCP responses.
    for path in list(parent.glob('*.json'))[:1000]:
        try:
            if json.loads(path.read_text())['expires'] < time.time():
                path.with_suffix('.bin').unlink(missing_ok=True); path.unlink()
        except (OSError, ValueError, KeyError):
            continue
    for path in list(parent.glob('*.bin'))[:1000]:
        if not path.with_suffix('.json').exists() and path.stat().st_mtime < time.time()-600:
            path.unlink(missing_ok=True)
    if len(list(parent.glob('*.json'))) >= 100:
        raise ValueError('Too many pending exports; download or wait for expiry')
    identifier = secrets.token_hex(16)
    path = parent / (identifier + '.bin')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
    atomic(parent / (identifier + '.json'), json.dumps({'name': name, 'media_type': media_type,
           'principal': principal.get('id', 'owner'), 'scope': scope, 'expires': time.time()+600}))
    return {'id': identifier, 'name': name, 'bytes': len(data), 'download_path': '/api/v2/commander/radius/exports/' + identifier, 'expires_in': 600}


def register(app, authorize, invoke, prefix):
    import wc_radius_jobs
    router = APIRouter(prefix=prefix + '/radius', tags=['RADIUS'])
    def owner(principal=Depends(authorize)):
        if principal['kind'] != 'browser':
            raise HTTPException(403, 'Use the local browser for raw configuration editing')
        return principal
    def changed(principal, action, operation, *args, **kwargs):
        result = invoke(operation, *args, **kwargs) if not kwargs else invoke(lambda: operation(*args, **kwargs))
        wc_integrations.audit(principal.get('id', 'owner'), 'radius.' + action)
        return result

    @router.get('/capabilities')
    def capabilities(_=Depends(authorize)):
        return {'engines': invoke(wc_radius.capabilities), 'analysis_installed': wc_radius_analysis.available(),
                'suite': 'commander-radius-2', 'native_version':'1.0.0-rc6', 'upload_limit_bytes': wc_radius_analysis.MAX_CAPTURE}

    @router.get('/interfaces')
    def interfaces(_=Depends(authorize)):
        return {'interfaces': sorted(p.name for p in Path('/sys/class/net').iterdir())}

    @router.get('/preferences')
    def preferences(_=Depends(authorize)):
        path=wc_radius.DATA/'preferences.json'
        return Preferences.model_validate(json.loads(path.read_text()) if path.is_file() else {}).model_dump()

    @router.put('/preferences')
    def save_preferences(body: Preferences, principal=Depends(owner)):
        wc_radius.DATA.mkdir(parents=True,exist_ok=True,mode=0o750)
        atomic(wc_radius.DATA/'preferences.json',body.model_dump_json())
        wc_integrations.audit(principal.get('id','owner'),'radius.preferences.save')
        return body.model_dump()

    @router.get('/source')
    def corresponding_source(_=Depends(authorize)):
        return FileResponse('/usr/share/doc/wc-radius-toolkit/source.tar.gz',filename='commander-radius-source.tar.gz',media_type='application/gzip')

    @router.post('/interfaces/{interface}/scan')
    def scan(interface: str, principal=Depends(owner)):
        import wc_radius_system
        return changed(principal,'interface.scan',wc_radius_system.scan,interface)

    @router.get('/system/{section}')
    def system(section: str, principal=Depends(owner)):
        import wc_radius_system
        return invoke(wc_radius_system.inspect,section)

    @router.post('/{engine}/restart')
    def restart_engine(engine: str, body: Restart, principal=Depends(owner)):
        return changed(principal,'engine.restart',wc_radius.restart,engine,body.debug_level)

    @router.get('/certificates')
    def certificates(_=Depends(authorize)):
        return invoke(wc_radius_pki.listing)

    @router.post('/certificates/generate')
    def generate(body: Generate, principal=Depends(authorize)):
        return changed(principal, 'certificate.generate', wc_radius_pki.generate, **body.model_dump(exclude={'id'}), cert_id=body.id)

    @router.post('/inputs', status_code=201)
    def private_input(body: PrivateInput, principal=Depends(authorize)):
        import wc_radius_inputs
        return JSONResponse(invoke(wc_radius_inputs.create, body.model_dump(exclude_none=True), principal), status_code=201, headers={'Cache-Control':'no-store'})

    @router.delete('/inputs/{identifier}')
    def delete_private_input(identifier: str, principal=Depends(authorize)):
        import wc_radius_inputs
        invoke(wc_radius_inputs.delete, identifier, principal)
        return {'deleted':True}

    @router.post('/certificates/regenerate-all')
    def regenerate(body: Regenerate, principal=Depends(authorize)):
        return changed(principal, 'certificate.regenerate', wc_radius_pki.regenerate_all, **body.model_dump())

    @router.post('/certificates/import')
    def import_cert(body: Import, principal=Depends(authorize)):
        return changed(principal, 'certificate.import', wc_radius_pki.import_identity, body.id, body.cert_pem, body.key_pem, body.replace)

    @router.delete('/certificates/{identifier}')
    def delete_cert(identifier: str, principal=Depends(authorize)):
        return changed(principal, 'certificate.delete', wc_radius_pki.delete, identifier)

    @router.post('/certificates/export')
    def export_cert(body: Export, principal=Depends(authorize)):
        scope = 'radius:secrets' if body.format == 'p12' else 'radius:read'
        _scope(principal, scope)
        data, name, media_type = invoke(wc_radius_pki.export, body.id, body.format, body.password)
        wc_integrations.audit(principal.get('id', 'owner'), 'radius.certificate.export')
        return JSONResponse(invoke(export_file, data, name, media_type, principal, scope), headers={'Cache-Control':'no-store'})

    @router.post('/users/{username}/certificate')
    def user_certificate(username: str, principal=Depends(authorize)):
        user = invoke(wc_radius_config.model, 'freeradius')['users'].get(username)
        if not user or user.get('method') != 'tls':
            raise HTTPException(400, 'Select a managed FreeRADIUS TLS user')
        return changed(principal, 'user.certificate', wc_radius_pki.generate, wc_radius_pki.user_id(username), username)

    @router.post('/profiles')
    def profile(body: Profile, principal=Depends(authorize)):
        data, name, media_type = invoke(wc_radius_profiles.generate, body.model_dump(exclude_none=True))
        wc_integrations.audit(principal.get('id', 'owner'), 'radius.profile.export')
        return JSONResponse(invoke(export_file, data, name, media_type, principal, 'radius:secrets'), headers={'Cache-Control':'no-store'})

    @router.get('/exports/{identifier}')
    def download_export(identifier: str, principal=Depends(authorize)):
        if not re.fullmatch(r'[0-9a-f]{32}', identifier):
            raise HTTPException(404, 'Export unavailable')
        parent = wc_radius.DATA / 'exports'
        metadata = parent / (identifier + '.json'); path = parent / (identifier + '.bin')
        if not metadata.is_file() or not path.is_file():
            raise HTTPException(404, 'Export unavailable')
        value = json.loads(metadata.read_text())
        if value['principal'] != principal.get('id', 'owner') or value['expires'] < time.time():
            raise HTTPException(404, 'Export unavailable')
        _scope(principal, value['scope'])
        try:
            metadata.unlink()  # Claim atomically; concurrent/repeated downloads cannot claim it twice.
        except FileNotFoundError:
            raise HTTPException(404, 'Export unavailable')
        def cleanup():
            metadata.unlink(missing_ok=True); path.unlink(missing_ok=True)
        return FileResponse(path, filename=value['name'], media_type=value['media_type'], headers={'Cache-Control':'no-store'}, background=BackgroundTask(cleanup))

    @router.get('/metering')
    def metering_catalog(_=Depends(authorize)):
        raise HTTPException(404, wc_radius_jobs.GONE['radius-metering'])

    @router.get('/tests')
    def catalog(_=Depends(authorize)):
        return invoke(wc_radius_analysis.catalog)

    @router.get('/tests/custom')
    def custom(_=Depends(authorize)):
        return invoke(wc_radius_analysis.custom_listing)

    @router.post('/tests/validate')
    def validate(body: Custom, _=Depends(authorize)):
        return invoke(wc_radius_analysis.validate, body.yaml)

    @router.put('/tests/custom/{identifier}')
    def custom_save(identifier: str, body: Custom, principal=Depends(authorize)):
        return changed(principal, 'test.save', wc_radius_analysis.custom_update, identifier, body.yaml)

    @router.delete('/tests/custom/{identifier}')
    def custom_delete(identifier: str, principal=Depends(authorize)):
        return changed(principal, 'test.delete', wc_radius_analysis.custom_update, identifier)

    @router.post('/captures', status_code=201)
    async def upload(request: Request, principal=Depends(authorize)):
        length = request.headers.get('content-length')
        if length and (not length.isdecimal() or int(length) > wc_radius_analysis.MAX_CAPTURE):
            raise HTTPException(413, 'Capture exceeds the 50 MiB upload limit')
        identifier = secrets.token_hex(16)
        directory = wc_results.TOOLS / 'radius' / identifier
        directory.mkdir(mode=0o700, parents=True)
        path = directory / 'uploaded.pcapng'
        total = 0
        try:
            with path.open('xb') as output:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > wc_radius_analysis.MAX_CAPTURE:
                        raise HTTPException(413, 'Capture exceeds the 50 MiB upload limit')
                    output.write(chunk)
            with path.open('rb') as incoming:
                if incoming.read(4) not in (b'\xd4\xc3\xb2\xa1', b'\xa1\xb2\xc3\xd4', b'\x4d\x3c\xb2\xa1', b'\xa1\xb2\x3c\x4d', b'\x0a\x0d\x0d\x0a'):
                    raise HTTPException(400, 'Upload a PCAP or PCAPNG capture')
            invoke(wc_results.create, 'radius', {'action':'upload', 'caller':principal.get('id','owner'), 'bytes':total}, 'completed', identifier)
            invoke(wc_results.link_directory, identifier, directory, 'radius')
            with wc_results.database() as db:
                artifact = db.execute('SELECT id FROM artifacts WHERE run_id=?', (identifier,)).fetchone()[0]
            return JSONResponse({'artifact_id':artifact, 'run_id':identifier, 'bytes':total}, status_code=201, headers={'Cache-Control':'no-store'})
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    @router.post('/runs', status_code=202)
    def submit(body: RadiusJob, principal=Depends(authorize)):
        if body.kind in wc_radius_jobs.GONE:
            raise HTTPException(404, wc_radius_jobs.GONE[body.kind])
        return invoke(wc_automation.submit, principal, body.request_id, body.model_dump(exclude={'request_id'}, exclude_none=True))

    @router.get('/reports')
    def reports(limit: int = 100, offset: int = 0, _=Depends(authorize)):
        return invoke(wc_results.listing, limit, offset, 'radius')

    @router.get('/reports/{identifier}')
    def report(identifier: str, findings_limit: int | None = None, findings_offset: int = 0, _=Depends(authorize)):
        return invoke(wc_radius_reports.get, identifier, findings_limit, findings_offset)

    @router.get('/reports/{identifier}/frames/{frame}')
    def packet_frame(identifier: str, frame: int, principal=Depends(authorize)):
        _scope(principal,'artifacts:read')
        return invoke(wc_radius_reports.frame,identifier,frame)

    @router.post('/reports/delete')
    def delete_reports(body: Selection, principal=Depends(authorize)):
        return changed(principal, 'report.delete', wc_radius_reports.delete, body.run_ids)

    @router.post('/reports/bundle')
    def bundle(body: Selection, principal=Depends(authorize)):
        _scope(principal, 'artifacts:read')
        path = invoke(wc_results.bundle, body.run_ids, [])
        return FileResponse(path, filename='commander-radius.zip', media_type='application/zip', headers={'Cache-Control':'no-store'}, background=BackgroundTask(path.unlink, missing_ok=True))

    @router.get('/{engine}/settings')
    def settings(engine: str, _=Depends(authorize)):
        return invoke(wc_radius_settings.public, engine)

    @router.put('/{engine}/settings')
    def save_settings(engine: str, body: Settings, principal=Depends(authorize)):
        return changed(principal, 'settings.save', wc_radius_settings.update, engine, body.model_dump(exclude_unset=True, exclude_none=True))

    @router.get('/{engine}/logs')
    def logs(engine: str, _=Depends(authorize)):
        return invoke(wc_radius_settings.logs, engine)

    @router.get('/{engine}/config/{key}')
    def configuration(engine: str, key: str, _=Depends(owner)):
        return JSONResponse(invoke(wc_radius_settings.configuration, engine, key), headers={'Cache-Control':'no-store'})

    @router.put('/{engine}/config/{key}')
    def save_configuration(engine: str, key: str, body: Configuration, principal=Depends(owner)):
        return changed(principal, 'config.save', wc_radius_settings.configuration, engine, key, body.content)

    app.include_router(router)

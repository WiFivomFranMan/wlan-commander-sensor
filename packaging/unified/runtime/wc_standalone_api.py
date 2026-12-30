"""Typed standalone interfaces; owner configuration remains browser-only."""
from typing import Literal
from wc_radius_routes import RadiusJob

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.background import BackgroundTask

import wc_integrations
import wc_automation
import wc_mqtt
import wc_parts
import wc_certificates
import wc_results
import wc_time
import wc_tailscale


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class TailscaleAction(Strict):
    action: Literal['connect', 'disconnect', 'logout', 'adopt']
    # An enrollment the console did not make: keep managing it, or hand it over.
    mode: Literal['manage_myself', 'commander'] | None = None

    @model_validator(mode='after')
    def adoption(self):
        if (self.action == 'adopt') != (self.mode is not None):
            raise ValueError('adopt takes a mode, and only adopt does')
        return self


class TailscaleSettings(Strict):
    """A partial update; wc_tailscale.validate checks values and the whole result."""
    control_url: str | None = Field(default=None, max_length=512)
    hostname: str | None = Field(default=None, max_length=63)
    accept_routes: bool | None = Field(default=None, strict=True)
    advertise_routes: list[str] | None = Field(default=None, max_length=64)
    advertise_exit_node: bool | None = Field(default=None, strict=True)
    exit_node: str | None = Field(default=None, max_length=253)
    exit_node_allow_lan_access: bool | None = Field(default=None, strict=True)
    ssh: bool | None = Field(default=None, strict=True)
    accept_dns: bool | None = Field(default=None, strict=True)
    advertise_tags: list[str] | None = Field(default=None, max_length=32)
    managed_by_owner: bool | None = Field(default=None, strict=True)
    version_policy: str | None = Field(default=None, max_length=80)
    # No length limit here: a validation error would echo the value back.
    # wc_tailscale.valid_auth_key limits it without repeating it.
    auth_key: str | None = None
    clear_auth_key: bool = Field(default=False, strict=True)


class TailscaleUpgrade(Strict):
    to: str | None = Field(default=None, max_length=64)


class Credential(Strict):
    name: str = Field(min_length=1, max_length=64)
    scopes: list[str] = Field(default_factory=lambda: ['health:read', 'results:read'], max_length=11)
    interfaces: list[str] = Field(default_factory=list, max_length=32)
    networks: list[str] = Field(default_factory=list, max_length=32)
    days: int = Field(default=90, ge=1, le=365, strict=True)
    max_seconds: int = Field(default=900, ge=1, le=900, strict=True)


class Job(Strict):
    request_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_.:-]+$')
    kind: Literal['scanner', 'capture', 'ping', 'trace', 'dns']
    interface: str | None = Field(default=None, max_length=15, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    frequency: int | None = Field(default=None, ge=2000, le=7200, strict=True)
    target: str | None = Field(default=None, min_length=1, max_length=253)
    seconds: int = Field(default=30, ge=1, le=900, strict=True)

    @model_validator(mode='after')
    def settings(self):
        if self.kind in ('scanner', 'capture'):
            if not self.interface or self.target is not None or (self.kind == 'scanner' and self.frequency is not None):
                raise ValueError('Radio jobs require an interface and compatible settings')
        elif not self.target or self.interface is not None or self.frequency is not None:
            raise ValueError('Network jobs require a target, without radio settings')
        return self


class MQTT(Strict):
    enabled: bool = Field(strict=True)
    host: str = Field(default='', max_length=253)
    port: int = Field(default=8883, ge=1, le=65535, strict=True)
    username: str = Field(default='', max_length=128)
    password: str | None = Field(default=None, max_length=512)
    ca_pem: str | None = Field(default=None, max_length=65536)
    client_cert_pem: str | None = Field(default=None, max_length=65536)
    client_key_pem: str | None = Field(default=None, max_length=65536)


class CSR(Strict):
    names: list[str] = Field(min_length=1, max_length=8)


class CertificateImport(Strict):
    chain_pem: str = Field(min_length=1, max_length=65536)
    ca_pem: str = Field(min_length=1, max_length=65536)


class ACME(Strict):
    enabled: bool = Field(strict=True)
    names: list[str] = Field(default_factory=list, max_length=8)
    directory_url: str = Field(default='', max_length=2048)
    ca_pem: str = Field(default='', max_length=65536)


class Bundle(Strict):
    run_ids: list[str] = Field(default_factory=list, max_length=100)
    artifact_ids: list[str] = Field(default_factory=list, max_length=100)


class TimeProbe(Strict):
    source: Literal['browser', 'manual'] = 'browser'


class TimeSample(TimeProbe):
    nonce: str = Field(pattern=r'^[0-9a-f]{48}$')
    boot_id: str = Field(min_length=1, max_length=64)
    utc_ns: int = Field(strict=True, ge=1767225600000000000, lt=4102444800000000000)
    rtt_ns: int = Field(strict=True, ge=0, le=2000000000)
    force: bool = Field(default=False, strict=True)


class TimeServer(Strict):
    host: str = Field(min_length=1, max_length=253)
    nts: bool = Field(default=False, strict=True)


class TimeSettings(Strict):
    public_fallback: bool = Field(strict=True)
    servers: list[TimeServer] = Field(default_factory=list, max_length=8)


def openapi_document(app, version):
    """FastAPI's schema plus who may call each operation, as GET /openapi.json serves it.

    Shared by that route and the offline release generator, so the published
    reference cannot drift from the device's own. ``version`` is the image
    release (wc_portal.release_version on a sensor); it replaces whatever the
    FastAPI object was constructed with.
    """
    import copy
    authorize, prefix = app.state.commander_authorize, app.state.commander_prefix
    value = copy.deepcopy(app.openapi())
    value['info']['version'] = version
    value['paths'] = {path: item for path, item in value['paths'].items() if not wc_parts.hidden(path.removeprefix(prefix))}
    value.setdefault('components', {})['securitySchemes'] = {
        'IntegrationBearer': {'type': 'http', 'scheme': 'bearer',
                              'description': 'Named integration credential; permissions are enforced for every operation'},
        'NativeBearer': {'type': 'http', 'scheme': 'bearer', 'description': 'Existing enrolled native-app token'},
        'BrowserSession': {'type': 'apiKey', 'in': 'cookie', 'name': 'wc_session',
                           'description': 'Owner browser session; mutations also require X-WC-CSRF'}}
    def has_authorization(dependant):
        return dependant.call is authorize or any(has_authorization(child) for child in dependant.dependencies)
    def owner_only(dependant):
        """A guard on the way to the route turns the phone app's token away. Asked of the guard, not listed here."""
        for guard in dependant.dependencies:
            if guard.call is authorize:
                continue
            if any(child.call is authorize for child in guard.dependencies):
                try:
                    guard.call(principal={'kind': 'native', 'username': 'wlanpi'})
                except HTTPException:
                    return True
            if owner_only(guard):
                return True
        return False
    def routes_in(routes):
        for route in routes:
            if hasattr(route, 'original_router'):
                yield from routes_in(route.original_router.routes)
            else:
                yield route
    # The standalone router is already included in app.routes.
    for route in routes_in(app.routes):
        if not hasattr(route, 'dependant') or not hasattr(route, 'methods') or not has_authorization(route.dependant):
            continue
        relative = route.path.removeprefix(prefix)
        browser_only = owner_only(route.dependant)
        for method in route.methods:
            operation = value['paths'].get(route.path_format, {}).get(method.lower())
            if operation is None:
                continue
            security = [{'BrowserSession': []}]
            if not browser_only:
                security.append({'NativeBearer': []})
                try:
                    wc_integrations.authorize_path({'kind': 'integration', 'scopes': wc_integrations.SCOPES}, method,
                                                   relative.replace('{identifier}', 'a' * 32).replace('{engine}', 'freeradius').replace('{username}', 'alice')
                                                   .replace('{path:path}', 'stats').replace('{frame}', '1').replace('{kind}', 'users'))
                    security.append({'IntegrationBearer': []})
                except PermissionError:
                    pass
            if relative == '/integrations/self':
                security = [{'IntegrationBearer': []}]
            operation['security'] = security
    return value


def register(app, authorize, invoke, prefix, version=lambda: 'unknown'):
    router = APIRouter(prefix=prefix, tags=['Standalone'])

    def owner(principal=Depends(authorize)):
        if principal['kind'] != 'browser':
            raise HTTPException(403, 'Sign in to the local console to manage integrations and trust')
        return principal

    def local_clock(request):
        # Nginx overwrites these with the real peer/server addresses. An onboard
        # kiosk shares the sensor's broken clock and cannot bootstrap itself.
        import ipaddress
        try:
            peer = ipaddress.ip_address(request.headers.get('x-real-ip', request.client.host))
            ingress = request.headers.get('x-wc-ingress')
            return peer.is_loopback or (ingress is not None and peer == ipaddress.ip_address(ingress))
        except ValueError:
            return False

    @router.get('/time')
    def time_status(request: Request, _=Depends(authorize)):
        try:
            wc_time.call(dict(op='demand'))  # keeps chronyc's 2 s cadence while the time view is open
        except (OSError, ValueError):
            pass  # snapshot() below still fails closed on a dead or stale daemon
        return JSONResponse({**wc_time.snapshot(), 'browser_clock_available': not local_clock(request)},
                            headers={'Cache-Control': 'no-store'})

    @router.post('/time/probe')
    def time_probe(body: TimeProbe, request: Request, principal=Depends(owner)):
        if body.source == 'browser' and local_clock(request):
            raise HTTPException(409, 'This console shares the sensor clock. Connect a paired phone or enter UTC manually')
        return invoke(wc_time.call, dict(op='probe', source=body.source,
                      principal='browser:' + principal['username']))

    @router.post('/time/sample')
    def time_sample(body: TimeSample, request: Request, principal=Depends(owner)):
        if body.source == 'browser' and local_clock(request):
            raise HTTPException(409, 'This console shares the sensor clock; use manual UTC or a paired phone')
        return invoke(wc_time.call, dict(op='sample', **body.model_dump(),
                      principal='browser:' + principal['username']))

    @router.put('/time/settings')
    def time_settings(body: TimeSettings, _=Depends(owner)):
        return invoke(wc_time.call, dict(op='configure', settings=body.model_dump()))

    @router.post('/time/network')
    def time_network(_=Depends(owner)):
        return invoke(wc_time.call, dict(op='select_network'))

    @router.get('/integrations/tailscale')
    def tailscale_status(_=Depends(owner)):
        return JSONResponse(invoke(wc_tailscale.status, include_login=True), headers={'Cache-Control': 'no-store'})

    @router.post('/integrations/tailscale')
    def tailscale_control(body: TailscaleAction, _=Depends(owner)):
        return JSONResponse(invoke(wc_tailscale.control, body.action, body.mode), headers={'Cache-Control': 'no-store'})

    @router.put('/integrations/tailscale/settings')
    def tailscale_settings(body: TailscaleSettings, _=Depends(owner)):
        changes = body.model_dump(exclude_none=True, exclude={'auth_key', 'clear_auth_key'})
        return JSONResponse(invoke(wc_tailscale.configure, changes, body.auth_key, body.clear_auth_key),
                            headers={'Cache-Control': 'no-store'})

    @router.post('/integrations/tailscale/upgrade')
    def tailscale_upgrade(body: TailscaleUpgrade, _=Depends(owner)):
        return JSONResponse(invoke(wc_tailscale.upgrade, body.to), headers={'Cache-Control': 'no-store'})

    @router.get('/integrations/credentials')
    def credentials(_=Depends(owner)):
        return invoke(wc_integrations.listing)

    @router.get('/integrations/self')
    def self_info(principal=Depends(authorize)):
        if principal['kind'] != 'integration':
            raise HTTPException(403, 'Use a named integration credential')
        return principal

    @router.post('/integrations/credentials')
    def create_credential(body: Credential, _=Depends(owner)):
        return JSONResponse(invoke(wc_integrations.create, **body.model_dump()), headers={'Cache-Control': 'no-store'})

    @router.delete('/integrations/credentials/{identifier}')
    def revoke(identifier: str, _=Depends(owner)):
        return invoke(wc_integrations.revoke, identifier)

    @router.get('/integrations/audit')
    def audit(_=Depends(owner)):
        return invoke(wc_integrations.audit_listing)

    @router.get('/integrations/summary')
    def summary(_=Depends(owner)):
        mqtt = invoke(wc_mqtt.status)
        certificate = invoke(wc_certificates.status)
        return {'mqtt': {'publisher': mqtt['publisher'], 'queue': mqtt['queue']},
                'certificate': certificate}

    @router.post('/integrations/jobs', status_code=202)
    def submit(body: Job | RadiusJob, principal=Depends(authorize)):
        spec = body.model_dump(exclude={'request_id'}, exclude_none=True)
        return invoke(wc_automation.submit, principal, body.request_id, spec)

    @router.get('/integrations/jobs')
    def jobs(principal=Depends(authorize)):
        return invoke(wc_automation.listing, principal)

    @router.get('/integrations/jobs/{identifier}')
    def job(identifier: str, principal=Depends(authorize)):
        return invoke(wc_automation.get, identifier, principal)

    @router.delete('/integrations/jobs/{identifier}')
    def cancel(identifier: str, principal=Depends(authorize)):
        return invoke(wc_automation.cancel, identifier, principal)

    @router.get('/integrations/mqtt')
    def mqtt_status(_=Depends(owner)):
        return invoke(wc_mqtt.status)

    @router.put('/integrations/mqtt')
    def mqtt_configure(body: MQTT, _=Depends(owner)):
        return invoke(wc_mqtt.configure, body.model_dump())

    @router.get('/security/certificate')
    def certificate(_=Depends(owner)):
        return invoke(wc_certificates.status)

    @router.post('/security/csr')
    def csr(body: CSR, _=Depends(owner)):
        return invoke(wc_certificates.csr, body.names)

    @router.put('/security/certificate')
    def import_certificate(body: CertificateImport, _=Depends(owner)):
        return invoke(wc_certificates.activate, body.chain_pem, body.ca_pem)

    @router.put('/security/acme')
    def configure_acme(body: ACME, _=Depends(owner)):
        return invoke(wc_certificates.configure_acme, **body.model_dump())

    @router.post('/results/bundle')
    def bundle(body: Bundle, _=Depends(owner)):
        path = invoke(wc_results.bundle, body.run_ids, body.artifact_ids)
        return FileResponse(path, filename='commander-investigation.zip', media_type='application/zip',
                            headers={'Cache-Control': 'no-store'}, background=BackgroundTask(path.unlink, missing_ok=True))

    @router.get('/openapi.json', include_in_schema=False)
    def schema(_=Depends(authorize)):
        return JSONResponse(openapi_document(app, version()), headers={'Cache-Control': 'no-store'})

    # The release generator (tools/release/generate-machine-refs.py) publishes
    # exactly what this route serves, for a version it names.
    app.state.commander_authorize = authorize
    app.state.commander_prefix = prefix

    app.include_router(router)

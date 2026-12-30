"""Additive authenticated Commander endpoints; existing API contracts stay intact."""
from typing import Literal
import subprocess

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from wlanpi_core.core.auth import verify_auth_wrapper

import wc_capabilities
import wc_jobs
import wc_resources

router = APIRouter(prefix='/commander', tags=['Commander'],
                   dependencies=[Depends(verify_auth_wrapper)])


class StartJob(BaseModel):
    model_config = ConfigDict(extra='forbid')
    interface: str = Field(min_length=1, max_length=15, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$')
    frequency: int | None = Field(default=None, ge=2000, le=7200)


def invoke(function, *args):
    try:
        return function(*args)
    except wc_resources.BusyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise HTTPException(status_code=503, detail='Tool runtime is unavailable; inspect the device journal') from error


@router.get('/capabilities')
def capabilities():
    return invoke(wc_capabilities.capabilities)


@router.get('/first-boot')
def first_boot():
    # Read-only: first-boot storage sizing and slot B preparation (wc_first_boot).
    import wc_first_boot
    return invoke(wc_first_boot.status)


@router.get('/tools')
def tools():
    return invoke(wc_resources.call, dict(op='status'))


@router.post('/tools/{tool}/start')
def start(tool: Literal['profiler', 'kismet', 'scanner'], request: StartJob):
    return invoke(wc_jobs.start, tool, request.interface, request.frequency)


@router.post('/tools/{tool}/stop')
def stop(tool: Literal['profiler', 'kismet', 'scanner']):
    return invoke(wc_jobs.stop, tool)


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['classic', 'hotspot', 'wconsole', 'server', 'bridge']
    interface: str | None = None
    ethernet: str | None = None
    tethers: list[str] | None = None
    ssid: str | None = None
    passphrase: str | None = None
    frequency: int | None = None
    serial: str | None = None
    baud: int | None = None
    dns: list[str] | None = None


@router.get('/mode')
def mode_status():
    import wc_modes
    return invoke(wc_modes.call, dict(op='status'))


@router.post('/mode')
def mode_change(request: ModeRequest):
    import wc_modes
    return invoke(wc_modes.call, dict(op='change', config=request.model_dump(exclude_none=True)))

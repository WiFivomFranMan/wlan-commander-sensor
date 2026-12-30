"""Authenticate and reserve legacy network mutations before their handlers run."""
import asyncio
from fastapi import Depends, HTTPException, Request
from wlanpi_core.core.auth import verify_auth_wrapper
import wc_resources


async def reserve_network(request: Request, authenticated=Depends(verify_auth_wrapper)):
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        yield
        return
    token = None
    holder = None
    try:
        try:
            token = wc_resources.call(dict(op='acquire', resources=['network', 'maintenance'],
                                           owner='Core API network operation'))['token']
            holder = await asyncio.create_subprocess_exec('/usr/local/sbin/wc-tools', 'hold',
                '--token', token, '--resource', 'network', '--resource', 'maintenance',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            ready = await asyncio.wait_for(holder.stdout.readline(), timeout=5)
            if ready != b'ready\n':
                raise ValueError('reservation worker failed')
        except wc_resources.BusyError as error:
            raise HTTPException(409, str(error)) from error
        except (OSError, ValueError, TimeoutError) as error:
            raise HTTPException(503, 'Network resource controller unavailable') from error
        yield
    finally:
        if holder and holder.returncode is None:
            try:
                holder.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(holder.wait(), timeout=5)
            except TimeoutError:
                holder.kill()
                await holder.wait()
        if token:
            # If the broker is restarting, the dead holder will be pruned on return.
            try:
                wc_resources.call(dict(op='release', token=token))
            except (OSError, ValueError):
                pass

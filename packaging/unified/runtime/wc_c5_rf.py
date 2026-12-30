"""Placeholder: controlling a radio transmitter is not part of this repository.

The sensor's own wc_c5_rf.py drives RF test boards inside a shielded box. This file keeps the web API
importable, so its tests run, and it refuses every start. Never copy it to a sensor.
"""


class RFController:
    def status(self, owner=None):
        return {'id': None, 'state': 'idle', 'idle_restored': None, 'active': False, 'mine': False,
                'operator_lease_seconds': 0, 'power_calibrated': False}

    def cancel_owner(self, owner, reason=''):
        pass

    def cancel_all(self, reason=''):
        pass

    async def start(self, owner, request):
        raise PermissionError('Not part of the public source')

    async def heartbeat(self, identifier, owner):
        raise ValueError('Unknown RF job')

    async def stop(self, identifier, owner):
        raise ValueError('Unknown RF job')


controller = RFController()

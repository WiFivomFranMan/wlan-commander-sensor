"""Access-log filters for the local web API.

The kiosk's health probe requests the setup state every few seconds for as
long as the panel is on. One line per success would make it most of the
journal, so successful polls of a quiet path are sampled; every failure, and
every other request, is still logged.
"""
import logging
import time


class SampleSuccessfulPolls(logging.Filter):
    """Pass one successful GET of `path` per `interval` seconds, all others."""

    def __init__(self, path, interval=600, clock=time.monotonic):
        super().__init__()
        self.path = path
        self.interval = float(interval)
        self.clock = clock
        self.last = None

    def filter(self, record):
        try:
            _client, method, full_path, _version, status = record.args
            status = int(status)
        except (TypeError, ValueError):
            return True
        if method != 'GET' or full_path.split('?', 1)[0] != self.path or status >= 400:
            return True
        now = self.clock()
        if self.last is not None and now - self.last < self.interval:
            return False
        self.last = now
        return True

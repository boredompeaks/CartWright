"""Where multiprocess metric values live, and the listener that serves them.

Nothing here may raise into a caller: a broken directory or a taken port costs
metrics, never the server. Imports no project module, because the gunicorn
master loads it without the app.
"""

import glob
import json
import logging
import os
import time

from prometheus_client import multiprocess, start_http_server, values
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.mmap_dict import MmapedDict

logger = logging.getLogger(__name__)

# Container-internal: no compose file publishes it and no proxy forwards to it.
PORT = 9808


def prepare(directory):
    """True when ``directory`` can hold metric files."""
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        logger.warning("metrics_disabled directory=%s", directory, exc_info=True)
        return False
    return True


def _readable(path):
    try:
        for key, *_ in MmapedDict.read_all_values_from_file(path):
            json.loads(key)
    except Exception:
        logger.warning("metrics_file_unreadable path=%s", path, exc_info=True)
        return False
    return True


def discard_unreadable(directory, pattern="*.db"):
    for path in glob.glob(os.path.join(directory, pattern)):
        if not _readable(path):
            try:
                os.remove(path)
            except OSError:
                logger.warning("metrics_file_stuck path=%s", path, exc_info=True)


def safe_value_class(identifier):
    """A multiprocess value that falls back to memory when its file fails."""
    store = values.MultiProcessValue(identifier)

    class SafeValue(values.MutexValue):
        _multiprocess = True
        fail_safe = True

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._shared = None
            try:
                self._shared = store(*args, **kwargs)
            except Exception:
                logger.warning("metrics_value_unshared", exc_info=True)

        def _mirror(self, method, *args):
            if self._shared is None:
                return
            try:
                getattr(self._shared, method)(*args)
            except Exception:
                self._shared = None
                logger.warning("metrics_value_unshared", exc_info=True)

        def inc(self, amount):
            super().inc(amount)
            self._mirror("inc", amount)

        def set(self, value, timestamp=None):
            super().set(value, timestamp)
            self._mirror("set", value, timestamp)

    return SafeValue


class MergedFiles:
    """Every process's values; an unreadable file is left out."""

    def __init__(self, directory):
        self.directory = directory

    def collect(self):
        try:
            paths = glob.glob(os.path.join(self.directory, "*.db"))
            return list(
                multiprocess.MultiProcessCollector.merge(
                    [path for path in paths if _readable(path)]
                )
            )
        except Exception:
            logger.warning("metrics_collect_failed", exc_info=True)
            return []


class Exposition:
    """``source`` plus gauges that must be judged at scrape time."""

    def __init__(self, source):
        self.source = source

    def collect(self):
        for family in self.source.collect():
            yield family
            if family.name == "cartwright_breaker_open_until_seconds":
                now = time.time()
                is_open = GaugeMetricFamily(
                    "cartwright_breaker_open",
                    "1 while a breaker refuses calls",
                    labels=["name"],
                )
                for sample in family.samples:
                    is_open.add_metric([sample.labels["name"]], sample.value > now)
                yield is_open


def serve(directory, port=PORT):
    """Serve ``directory`` from a daemon thread; None when that is impossible."""
    try:
        server, _ = start_http_server(port, registry=Exposition(MergedFiles(directory)))
    except Exception:
        logger.warning("metrics_listener_disabled port=%s", port, exc_info=True)
        return None
    return server

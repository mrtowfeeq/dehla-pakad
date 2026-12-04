"""In-process performance metrics: latency distributions, counters and maxima, kept in memory only.

Names are fixed strings chosen by the code (never user input), values are durations or counts. Nothing here
records message contents, card data, tokens, IP addresses or voice signalling payloads. A summary is written
to the log once a minute (``log_worker``) and shown on Admin > System health (``snapshot``).
Thread-safe: database timings arrive from the driver's monitoring callbacks.
"""
import asyncio
import json
import logging
import threading
import time
from collections import deque

from pymongo import monitoring

log = logging.getLogger("dehla.perf")

RESERVOIR = 1024  # most recent samples kept per metric, for the percentiles


class _Series:
    __slots__ = ("samples", "count", "total", "max")

    def __init__(self):
        self.samples = deque(maxlen=RESERVOIR)
        self.count, self.total, self.max = 0, 0.0, 0.0

    def add(self, value):
        self.samples.append(value)
        self.count += 1
        self.total += value
        self.max = max(self.max, value)

    def summary(self):
        ordered = sorted(self.samples)
        if not ordered:
            return {"count": self.count}

        def pick(q):
            return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000, 2)

        return {"count": self.count, "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99),
                "max_ms": round(self.max * 1000, 2), "mean_ms": round(self.total / self.count * 1000, 2)}


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._series: dict[str, _Series] = {}
        self._counters: dict[str, int] = {}
        self._maxima: dict[str, float] = {}
        self.started = time.time()

    def observe(self, name, seconds):
        with self._lock:
            series = self._series.get(name)
            if series is None:
                series = self._series[name] = _Series()
            series.add(max(0.0, float(seconds)))

    def incr(self, name, amount=1):
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    def high_water(self, name, value):
        with self._lock:
            if value > self._maxima.get(name, 0):
                self._maxima[name] = value

    def snapshot(self, reset=False):
        with self._lock:
            data = {"since": self.started, "latency": {k: v.summary() for k, v in sorted(self._series.items())},
                    "counters": dict(sorted(self._counters.items())), "maxima": dict(sorted(self._maxima.items()))}
            if reset:
                self._series.clear()
                self._counters.clear()
                self._maxima.clear()
                self.started = time.time()
        return data


METRICS = Metrics()


class DatabaseTimings(monitoring.CommandListener):
    """Duration of every database command, by command name only (no filter, document or collection)."""

    def started(self, event):
        pass

    def succeeded(self, event):
        METRICS.observe(f"db.{_command(event.command_name)}", event.duration_micros / 1_000_000)

    def failed(self, event):
        METRICS.observe(f"db.{_command(event.command_name)}", event.duration_micros / 1_000_000)
        METRICS.incr("db.failed")


_KNOWN_COMMANDS = {"find", "insert", "update", "delete", "findAndModify", "aggregate", "count", "getMore",
                   "createIndexes", "listIndexes", "ping", "hello", "isMaster", "endSessions", "distinct",
                   "commitTransaction", "abortTransaction", "killCursors"}


def _command(name):
    return name if name in _KNOWN_COMMANDS else "other"


async def loop_lag_monitor(interval=0.5):
    """How late the event loop wakes a sleeping task: any CPU-bound or blocking work shows up here."""
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(interval)
        lag = max(0.0, loop.time() - start - interval)
        METRICS.observe("event_loop.lag", lag)
        if lag > 0.25:
            METRICS.incr("event_loop.lag_over_250ms")


async def log_worker(interval=60.0):
    while True:
        await asyncio.sleep(interval)
        try:
            log.info("perf %s", json.dumps(METRICS.snapshot(reset=True), separators=(",", ":")))
        except Exception:  # noqa: BLE001 - metrics must never disturb the service
            log.warning("performance summary could not be written")


class timer:
    """``with timer("name"):`` records the block's duration."""

    __slots__ = ("name", "start")

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc):
        METRICS.observe(self.name, time.perf_counter() - self.start)
        return False

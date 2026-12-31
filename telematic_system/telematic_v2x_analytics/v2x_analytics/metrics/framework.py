"""Metrics framework: reads raw messages in 5-minute windows, decodes them, assigns sites and
passes them to the metric modules. Modules only see decoded messages (see modules/example).

A window is processed whenever its number of raw rows differs from the number it had when it was
last processed (table metrics_progress). That one rule covers the first backfill, live data,
late or backfilled files and restarts, without state files. A window still filling up is
therefore processed more than once, so modules must give the same rows for the same messages.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

from ..codec import J2735Codec, J2735DecodeError
from ..common.config import RAW_TABLE
from ..common.influx import InfluxClient, Row
from .sites import Sites, sender_id

log = logging.getLogger(__name__)

WINDOW_MS = 300_000
DAY_MS = 86_400_000          # queries cover a day at most: InfluxDB 3 Core limits the files per query
PROGRESS_TABLE = "metrics_progress"
# Counting the rows of every window takes seconds on a full retention, so most passes only look
# at the recent windows, where live data and late files land (the ingestor re-lists 2 hours).
RECENT_MS = 3 * 3_600_000
FULL_SCAN_MS = 600_000       # how often the whole retention is checked, e.g. for a backfill
PARALLEL_MIN_PAYLOADS = 2_000    # fewer payloads than this decode faster in this process


@dataclass
class Message:
    source: str
    msg_type: str
    site: str
    sender_id: str | None
    received_ms: int
    msg: dict                # decoded message body; shared by identical payloads, so don't change it
    size: int = 0            # bytes of the encoded J2735 message

    def tags(self) -> dict:
        """The tags every metric row carries, so any dashboard can filter any table the same way."""
        return {"source": self.source, "msg_type": self.msg_type, "site": self.site, "sender_id": self.sender_id}


class MetricModule:
    """Base class of a metric. A subclass in modules/<name>/ is found by its `name`."""

    name = ""
    msg_types: set[str] | None = None        # message types wanted; None = all
    version = 1              # raise when the rows written change, so the saved windows are computed again
    registry: dict[str, type[MetricModule]] = {}

    def __init_subclass__(cls):
        MetricModule.registry[cls.name] = cls

    def __init__(self, writer, sites: Sites | None = None):
        self.writer, self.sites = writer, sites

    def write(self, table: str, tags: dict, fields: dict, time_ms: int) -> None:
        self.writer.write(Row(table, tags, fields, time_ms * 1_000_000))     # the writer takes nanoseconds

    def process(self, window_ms: int, msgs: list[Message]) -> None:
        """Write the rows for the window starting at window_ms; msgs are in receive order. May be
        called again for the same window with more messages: use times taken from the messages,
        so rows overwrite."""
        raise NotImplementedError

    def close(self) -> None:
        """Called once at shutdown."""


_codec = None                # one per process: the Decoder's workers each load their own


def _load_codec() -> None:
    global _codec
    _codec = J2735Codec()


def _decode(payloads: list[str]) -> list:
    frames = []
    for payload in payloads:
        try:
            frames.append(_codec.decode(payload))
        except J2735DecodeError:             # a payload that isn't valid J2735: skipped and counted
            frames.append(None)
    return frames


class Decoder:
    """Decodes payloads in `workers` processes, one codec each: decoding is CPU-bound pure Python,
    so threads would not use more than one core."""

    def __init__(self, workers: int):
        _load_codec()
        self.workers = workers
        self.pool = ProcessPoolExecutor(workers, initializer=_load_codec) if workers > 1 else None

    def decode(self, payloads: list[str]) -> list:
        """The decoded frame of each payload, in the same order; None for one that isn't valid J2735."""
        if not self.pool or len(payloads) < PARALLEL_MIN_PAYLOADS:
            return _decode(payloads)
        chunk_size = -(-len(payloads) // (self.workers * 4))     # 4 chunks per worker, so none waits on a slow one
        chunks = [payloads[i:i + chunk_size] for i in range(0, len(payloads), chunk_size)]
        return [frame for chunk_frames in self.pool.map(_decode, chunks) for frame in chunk_frames]

    def close(self) -> None:
        if self.pool:
            self.pool.shutdown()


def _time_between(start_ms: int, end_ms: int) -> str:
    return f"time >= to_timestamp_nanos({start_ms * 1_000_000}) AND time < to_timestamp_nanos({end_ms * 1_000_000})"


def _day_ranges(start_ms: int, end_ms: int):
    return ((day_start, min(day_start + DAY_MS, end_ms)) for day_start in range(start_ms, end_ms, DAY_MS))


class MetricsRunner:
    """Finds the windows whose raw rows changed and runs the metric modules on each."""

    def __init__(self, influx: InfluxClient, raw_db: str, metrics_db: str, modules: list[type[MetricModule]],
                 sites: Sites, decoder: Decoder, retention_hours: int, stop: threading.Event | None = None):
        self.influx, self.raw_db, self.metrics_db = influx, raw_db, metrics_db
        self.writer = influx.writer(metrics_db)
        self.modules = [module(self.writer, sites) for module in modules]
        # saved with each window, see cycle()
        self.module_versions = ",".join(sorted(f"{module.name}:{module.version}" for module in self.modules))
        # the message types the modules use, None = all: the other types are not read or decoded
        wanted = [module.msg_types for module in self.modules]
        self.msg_types = None if None in wanted or not wanted else sorted(set().union(*wanted))
        self.sites, self.decoder = sites, decoder
        self.retention_ms = retention_hours * 3_600_000
        self.stop = stop or threading.Event()
        self.processed_rows: dict[int, int] | None = None    # window start -> raw rows when last processed
        self.last_full_scan_ms = 0

    def cycle(self, now_ms: int | None = None) -> dict:
        """Process every window whose raw row count changed. Returns counts."""
        now_ms = now_ms or int(time.time() * 1000)
        retention_start = (now_ms - self.retention_ms) // WINDOW_MS * WINDOW_MS + WINDOW_MS
        if self.processed_rows is None:
            # only windows computed by the same modules count as processed, so a newly enabled
            # metric gets the whole retention
            saved = [row for day_start, day_end in _day_ranges(retention_start, now_ms) for row in self.influx.query(
                self.metrics_db, f"SELECT CAST(time AS BIGINT) AS window_ns, n_rows, modules FROM {PROGRESS_TABLE} "
                                 f"WHERE {_time_between(day_start, day_end)}")]
            self.processed_rows = {row["window_ns"] // 1_000_000: row["n_rows"] for row in saved
                                   if row["modules"] == self.module_versions}
        full_scan = now_ms - self.last_full_scan_ms >= FULL_SCAN_MS
        # from a window start: a partly counted window would never match its saved count
        recent_start = max(retention_start, (now_ms - RECENT_MS) // WINDOW_MS * WINDOW_MS)
        raw_rows = self._raw_rows_per_window(retention_start if full_scan else recent_start, now_ms)
        stats = {"windows": 0, "messages": 0, "undecodable": 0, "duplicates": 0}
        for window_start in sorted(raw_rows):
            if self.stop.is_set():
                break
            if self.processed_rows.get(window_start) != raw_rows[window_start]:
                self.processed_rows[window_start] = self._process(window_start, stats)
        if full_scan and not self.stop.is_set():
            self.last_full_scan_ms = now_ms              # only once it completed, so a failed scan is retried
        self.writer.flush()
        self.processed_rows = {window_start: n_rows for window_start, n_rows in self.processed_rows.items()
                               if window_start >= retention_start}
        return stats

    def _wanted_rows(self, start_ms: int, end_ms: int) -> str:
        """The condition for the raw rows of a time range that a module uses."""
        if self.msg_types is None:
            return _time_between(start_ms, end_ms)
        types = ", ".join(f"'{msg_type}'" for msg_type in self.msg_types)
        return f"{_time_between(start_ms, end_ms)} AND msg_type IN ({types})"

    def _raw_rows_per_window(self, start_ms: int, end_ms: int) -> dict[int, int]:
        return {row["window_ns"] // 1_000_000: row["n_rows"] for day_start, day_end in _day_ranges(start_ms, end_ms)
                for row in self.influx.query(
                    self.raw_db, "SELECT CAST(date_bin(INTERVAL '5 minutes', time) AS BIGINT) AS window_ns, "
                                 f"count(*) AS n_rows FROM {RAW_TABLE} WHERE {self._wanted_rows(day_start, day_end)} "
                                 "GROUP BY 1")}

    def _process(self, window_start: int, stats: dict) -> int:
        """Run the modules on one window's messages. Returns the window's raw row count."""
        started = time.perf_counter()
        rows = self.influx.query(
            self.raw_db, f"SELECT CAST(time AS BIGINT) AS time_ns, source, msg_type, payload FROM {RAW_TABLE} WHERE "
                         f"{self._wanted_rows(window_start, window_start + WINDOW_MS)} ORDER BY time")
        read_done = time.perf_counter()
        payloads = list(dict.fromkeys(row["payload"] for row in rows))     # e.g. a MAP repeats unchanged
        frames = dict(zip(payloads, self.decoder.decode(payloads)))
        decode_done = time.perf_counter()
        messages, deliveries = [], set()
        for row in rows:
            received_ms, frame = row["time_ns"] // 1_000_000, frames[row["payload"]]
            delivery = (row["source"], row["payload"], received_ms)
            if delivery in deliveries:                   # one source delivering the same message twice
                stats["duplicates"] += 1
            elif frame is None or not isinstance(frame["value"], list):   # not J2735, or an unknown message id
                stats["undecodable"] += 1
            else:
                deliveries.add(delivery)
                body = frame["value"][1]
                sender = sender_id(row["msg_type"], body)
                messages.append(Message(row["source"], row["msg_type"], self.sites.site(sender), sender,
                                        received_ms, body, len(row["payload"]) // 2))
        rejected_before = self.writer.rejected_batches
        for module in self.modules:
            module.process(window_start, messages if module.msg_types is None
                           else [message for message in messages if message.msg_type in module.msg_types])
        self.writer.flush()
        if self.writer.rejected_batches != rejected_before:     # don't mark the window processed without its results
            raise RuntimeError(f"InfluxDB rejected metric rows of window {window_start}; see the error above")
        self.writer.write(Row(PROGRESS_TABLE, {}, {"n_rows": len(rows), "modules": self.module_versions},
                              window_start * 1_000_000))          # sent with the next flush
        finished = time.perf_counter()
        stats["windows"] += 1
        stats["messages"] += len(messages)
        log.info("window %s: %d rows, %d decoded, %.1f s (read %.1f, decode %.1f, modules+write %.1f)",
                 time.strftime("%Y-%m-%d %H:%M", time.gmtime(window_start / 1000)), len(rows), len(payloads),
                 finished - started, read_done - started, decode_done - read_done, finished - decode_done)
        return len(rows)

    def close(self) -> None:
        for module in self.modules:
            module.close()
        self.writer.flush()
        self.decoder.close()

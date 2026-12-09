"""S3 ingestor: files of V2X messages in an S3 bucket -> raw messages in InfluxDB (undecoded).

The ingestor walks the bucket hour by hour, downloads the files it hasn't read and writes one
row per message. Everything specific to a data source (where its files are, how a file is read,
what a record holds) is in a layout: see S3Layout here and the layouts folder.

Table v2x_message, one row per message:
  tags    source, msg_type, and the layout's tags for the file
  fields  payload (MessageFrame hex), the layout's fields for the record, ingested_ms
  time    receive time (ns), with number % 1e6 in the sub-ms digits
number is the record's own number in its source (for the ODE, the Kafka offset). Folding it
into the time keeps messages received in the same ms apart without a tag per message (one
series per row), and re-reading a file rewrites the same rows. ingested_ms lets readers find
rows that arrived late or by backfill, whose time is old.

One ingestor per layout (one stream of files); the service runs each in its own thread. Its
progress file keeps the files read in the last few hours and the latest hour read. With no
progress file, reading starts at now minus the raw retention: older data would be dropped on
arrival.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Iterable, NamedTuple

from ..common.config import RAW_TABLE as TABLE
from ..common.influx import fields_text, line_prefix

log = logging.getLogger(__name__)

UTC = dt.timezone.utc


class Record(NamedTuple):
    """One message read from a file."""
    time_ms: int        # when the message was received
    number: int         # the record's own number in its source; must not change between reads
    msg_type: str       # J2735 type: SPAT, MAP, ...
    payload: str        # MessageFrame hex
    fields: dict        # more fields to store with the row


class S3Layout:
    """One stream of files in a bucket: where its files are and how to read them.
    A new data source is a subclass of this in the layouts folder."""

    source = ""             # value of the `source` tag
    name = ""               # the stream, in logs and as the thread name
    progress_file = ""      # file name of this stream's ReadProgress
    # Files can be written after their hour has passed, so each poll lists this many hours
    # again before the latest one read and reads any file it hasn't seen.
    relist_hours = 0

    def keys(self, s3, bucket: str, hour: dt.datetime) -> list[str]:
        """Keys of the files that hold this stream's messages of one UTC hour."""
        raise NotImplementedError

    def lines(self, body: bytes) -> list[str]:
        """The records of a downloaded file, as text. Runs in a download thread."""
        return [line for line in gzip.decompress(body).decode("utf-8").splitlines() if line.strip()]

    def file_tags(self, key: str) -> dict:
        """Tags shared by every row of a file, besides source and msg_type."""
        return {}

    def records(self, key: str, lines: list[str]) -> Iterable[Record | None]:
        """A Record per line; None for a line that can't be read (it is counted, not stored)."""
        raise NotImplementedError


def hour_of(moment: dt.datetime) -> dt.datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


class ReadProgress:
    """Latest hour read and, per recent hour, the keys of the files read."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
        except FileNotFoundError:
            self.data = {}
        except ValueError:                       # e.g. cut short by a power loss
            log.warning("unreadable progress file %s; reading the retention window again", path)
            self.data = {}
        self.data.setdefault("hour", None)
        self.data.setdefault("read", {})

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f)
            f.flush()
            os.fsync(f.fileno())                 # else a power loss can leave an empty file after the rename
        tmp.replace(self.path)


class FairSlots:
    """At most `n` holders; waiters are served first come, first served.
    threading.Semaphore isn't: a thread that releases a slot can take it straight back, so one
    stream's backfill kept every slot and another stream's few live files waited behind it."""

    def __init__(self, n: int):
        self.free, self.waiters, self.lock = n, deque(), threading.Lock()

    def __enter__(self):
        with self.lock:
            if self.free and not self.waiters:
                self.free -= 1
                return self
            turn = threading.Event()
            self.waiters.append(turn)
        turn.wait()                                 # the releasing thread hands its slot over
        return self

    def __exit__(self, *exc):
        with self.lock:
            if self.waiters:
                self.waiters.popleft().set()
            else:
                self.free += 1


class S3Ingestor:
    """Reads one layout's stream. Not thread-safe: use one instance (and writer) per thread."""

    def __init__(self, s3, pool, writer, bucket: str, layout: S3Layout, retention_hours: int,
                 progress: ReadProgress, download_slots: FairSlots, stop: threading.Event | None = None,
                 in_flight: int = 16):
        if not bucket:
            raise ValueError("V2X_S3_BUCKET must be set")
        self.s3, self.pool, self.writer, self.progress = s3, pool, writer, progress
        self.bucket, self.layout, self.name = bucket, layout, layout.name
        self.retention = dt.timedelta(hours=retention_hours)
        # shared by all streams: caps total downloads on the host, served in turn (see FairSlots)
        self.download_slots = download_slots
        self.stop = stop or threading.Event()
        self.in_flight = in_flight                  # files downloaded ahead of parsing; bounds memory

    def poll(self, now: dt.datetime | None = None) -> dict:
        """Read every unread file from the re-list window (or the retention start) to now.
        Returns counts."""
        now = now or dt.datetime.now(UTC)
        oldest = now - self.retention
        latest_read = self.progress.data["hour"]
        start = oldest
        if latest_read:
            relist_from = dt.datetime.fromisoformat(latest_read) - dt.timedelta(hours=self.layout.relist_hours)
            start = max(oldest, relist_from)
        stats, hour = Counter(), hour_of(start)
        while hour <= now and not self.stop.is_set():
            if not self._ingest_hour(hour, int(oldest.timestamp() * 1000), stats):
                break
            hour += dt.timedelta(hours=1)
        self.progress.save()
        return dict(stats)

    def _ingest_hour(self, hour: dt.datetime, oldest_ms: int, stats: Counter) -> bool:
        """Read the unread files of one hour. False if stopped (the hour is read again)."""
        started = time.perf_counter()
        progress, hour_text = self.progress.data, hour.isoformat()
        already_read = set(progress["read"].get(hour_text, ()))
        keys = [key for key in self.layout.keys(self.s3, self.bucket, hour) if key not in already_read]
        # seconds per step, so the log shows whether S3 or InfluxDB is the slow part
        took = {"list": time.perf_counter() - started, "fetch": 0.0, "parse": 0.0, "write": 0.0}
        sent_before = self.writer.send_s
        for i in range(0, len(keys), self.in_flight):
            if self.stop.is_set():
                return False
            chunk = keys[i:i + self.in_flight]
            downloads = self.pool.map(self._fetch, chunk)
            for key in chunk:
                fetch_started = time.perf_counter()
                lines = next(downloads)
                parse_started = time.perf_counter()
                self._write_file(key, lines, oldest_ms, stats)
                took["fetch"] += parse_started - fetch_started
                took["parse"] += time.perf_counter() - parse_started
        sent_while_parsing = self.writer.send_s - sent_before   # full batches are sent while parsing
        self.writer.flush()                             # rows are stored before the files are marked read
        took["write"] = self.writer.send_s - sent_before
        took["parse"] = max(0.0, took["parse"] - sent_while_parsing)
        if keys:
            progress["read"].setdefault(hour_text, []).extend(keys)
            stats["files"] += len(keys)
            log.info("%s %s: %d files, %d messages so far, %.1f s (%s)", self.name, f"{hour:%Y-%m-%d %H}h",
                     stats["files"], stats["messages"], sum(took.values()),
                     ", ".join(f"{step} {seconds:.1f}" for step, seconds in took.items()))
        progress["hour"] = hour_text
        keep_from = (hour - dt.timedelta(hours=self.layout.relist_hours)).isoformat()
        progress["read"] = {h: read for h, read in progress["read"].items() if h >= keep_from}
        if keys:                                        # per hour read, so a restart mid-backfill resumes here;
            self.progress.save()                        # not per empty hour (a fresh start walks the retention)
        return True

    def _write_file(self, key: str, lines: list[str], oldest_ms: int, stats: Counter) -> None:
        file_tags = {"source": self.layout.source, **self.layout.file_tags(key)}
        prefixes = {}                                   # msg_type -> table and tags part of the line
        ingested_ms = int(time.time() * 1000)
        for record in self.layout.records(key, lines):
            if record is None or not isinstance(record.payload, str):
                stats["bad_lines"] += 1
                continue
            if record.time_ms < oldest_ms:
                stats["older_than_retention"] += 1
                continue
            prefix = prefixes.get(record.msg_type)
            if prefix is None:
                prefix = prefixes[record.msg_type] = line_prefix(TABLE, {**file_tags, "msg_type": record.msg_type})
            fields = fields_text({"payload": record.payload, **record.fields, "ingested_ms": ingested_ms})
            self.writer.write_line(f"{prefix} {fields} {record.time_ms * 1_000_000 + (record.number % 1_000_000)}")
            stats["messages"] += 1

    def _fetch(self, key: str) -> list[str]:
        with self.download_slots:
            body = self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        try:
            return self.layout.lines(body)
        except (OSError, EOFError, UnicodeDecodeError):   # objects are immutable: retrying would stall the stream
            log.error("%s: unreadable object skipped: %s", self.name, key)
            return []

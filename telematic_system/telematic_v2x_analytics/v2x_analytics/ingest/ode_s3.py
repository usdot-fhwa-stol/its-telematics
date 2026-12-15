"""ODE S3 ingestor: ODE Kafka topic backups in S3 -> raw V2X messages in InfluxDB (undecoded).

Reads the compact files the ODE's Kafka S3 sink writes (UTC hour folders, one JSON per line):
  s3://<bucket>/<archive>/compact/topic.<Topic>/year=YYYY/month=MM/day=DD/hour=HH/
      topic.<Topic>+<partition>+<start offset>.json.gz
  line: {"asn1": "<MessageFrame hex>", "odeReceivedAt": "<ISO UTC>", "originIp": "..."}

Table v2x_message, one row per message:
  tags    source=ode, msg_type, archive, topic, partition
  fields  payload (MessageFrame hex), origin_ip, offset, ingested_ms
  time    odeReceivedAt (ns), with offset % 1e6 in the sub-ms digits
offset = file start offset + line number, the Kafka record's own identity. Folding it into the
time keeps messages received in the same ms apart without a tag per message (one series per
row), and re-reading a file rewrites the same rows. ingested_ms lets readers find rows that
arrived late or by backfill, whose time is old.

One ingestor per topic (message type); the service runs each in its own thread. Its state file
keeps the names of the files read in the last few hours and the latest hour read. With no
state, reading starts at now minus the raw retention: older data would be dropped on arrival.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import re
import threading
import time
from collections import Counter, deque
from pathlib import Path

from ..common.influx import fields_text, line_prefix

log = logging.getLogger(__name__)

UTC = dt.timezone.utc
SOURCE = "ode"
TABLE = "v2x_message"
TOPICS = {"SPAT": "OdeSpatJson", "MAP": "OdeMapJson", "TIM": "OdeTimJson", "BSM": "OdeBsmJson",
          "PSM": "OdePsmJson", "SDSM": "OdeSdsmJson"}
FILE_RE = re.compile(r"topic\.\w+\+(?P<partition>\d+)\+(?P<offset>\d+)\.json\.gz$")
# The sink can write a file after its hour folder has passed, even after later files of the same
# partition, so each poll re-lists this many hours before the latest one read and reads any file
# whose name it hasn't seen.
RELIST_HOURS = 2


def topics_for(msg_types: list[str]) -> dict[str, str]:
    """J2735 message types -> ODE topic names."""
    unknown = [t for t in msg_types if t not in TOPICS]
    if unknown:
        raise ValueError(f"no ODE topic for message types {unknown}; supported: {sorted(TOPICS)}")
    return {t: TOPICS[t] for t in msg_types}


def to_ms(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def hour_of(t: dt.datetime) -> dt.datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def state_file(state_dir: Path, archive: str, msg_type: str) -> Path:
    return state_dir / f"ode_s3_{archive.replace('/', '_')}_{TOPICS[msg_type]}.json"   # archive may be a path


class ReadProgress:
    """Latest hour read and, per recent hour folder, the names of the files read."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
        except FileNotFoundError:
            self.data = {}
        except ValueError:                       # e.g. cut short by a power loss
            log.warning("unreadable state %s; reading the retention window again", path)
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
    type's backfill kept every slot and another type's few live files waited behind it."""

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


class OdeS3Ingestor:
    """Reads one ODE topic. Not thread-safe: use one instance (and writer) per thread."""

    def __init__(self, s3, pool, writer, bucket: str, archive: str, msg_type: str, retention_hours: int,
                 state: ReadProgress, download_slots: FairSlots, stop: threading.Event | None = None,
                 in_flight: int = 16):
        if not bucket or not archive:
            raise ValueError("V2X_S3_BUCKET and V2X_S3_ARCHIVE must be set")
        self.s3, self.pool, self.writer, self.state = s3, pool, writer, state
        self.bucket, self.archive = bucket, archive
        self.msg_type, self.topic = msg_type, topics_for([msg_type])[msg_type]
        self.retention = dt.timedelta(hours=retention_hours)
        # shared by all types: caps total downloads on the host, served in turn (see FairSlots)
        self.download_slots = download_slots
        self.stop = stop or threading.Event()
        self.in_flight = in_flight                  # files downloaded ahead of parsing; bounds memory

    def poll(self, now: dt.datetime | None = None) -> dict:
        """Read every unread file from the re-list window (or the retention start) to now.
        Returns counts."""
        now = now or dt.datetime.now(UTC)
        oldest = now - self.retention
        saved = self.state.data["hour"]
        start = max(oldest, dt.datetime.fromisoformat(saved) - dt.timedelta(hours=RELIST_HOURS)) if saved else oldest
        stats, h = Counter(), hour_of(start)
        while h <= now and not self.stop.is_set():
            if not self._ingest_hour(h, int(oldest.timestamp() * 1000), stats):
                break
            h += dt.timedelta(hours=1)
        self.state.save()
        return dict(stats)

    def _ingest_hour(self, h: dt.datetime, oldest_ms: int, stats: Counter) -> bool:
        """Read the unread files of one hour folder. False if stopped (the hour is read again)."""
        t0 = time.perf_counter()
        st, hour = self.state.data, h.isoformat()
        seen = set(st["read"].get(hour, ()))
        files = [k for k in self._keys(h) if k.rsplit("/", 1)[-1] not in seen]
        # seconds per step, so the log shows whether S3 or InfluxDB is the slow part
        took = {"list": time.perf_counter() - t0, "fetch": 0.0, "parse": 0.0, "write": 0.0}
        sent0 = self.writer.send_s
        for i in range(0, len(files), self.in_flight):
            if self.stop.is_set():
                return False
            chunk = files[i:i + self.in_flight]
            fetched = self.pool.map(self._fetch, chunk)
            for key in chunk:
                t1 = time.perf_counter()
                lines = next(fetched)
                t2 = time.perf_counter()
                self._write_file(key, lines, oldest_ms, stats)
                took["fetch"] += t2 - t1
                took["parse"] += time.perf_counter() - t2
        in_loop = self.writer.send_s - sent0            # full batches are sent while parsing
        self.writer.flush()                             # rows are stored before the files are marked read
        took["write"] = self.writer.send_s - sent0
        took["parse"] = max(0.0, took["parse"] - in_loop)
        if files:
            st["read"].setdefault(hour, []).extend(k.rsplit("/", 1)[-1] for k in files)
            stats["files"] += len(files)
            log.info("%s %s: %d files, %d messages so far, %.1f s (%s)", self.msg_type, f"{h:%Y-%m-%d %H}h",
                     stats["files"], stats["messages"], sum(took.values()),
                     ", ".join(f"{k} {v:.1f}" for k, v in took.items()))
        st["hour"] = hour
        keep_from = (h - dt.timedelta(hours=RELIST_HOURS)).isoformat()
        st["read"] = {k: v for k, v in st["read"].items() if k >= keep_from}
        if files:                                       # per hour read, so a restart mid-backfill resumes here;
            self.state.save()                           # not per empty hour (a fresh start walks the retention)
        return True

    def _write_file(self, key: str, lines: list[str], oldest_ms: int, stats: Counter) -> None:
        m = FILE_RE.search(key)
        first = int(m["offset"])
        prefix = line_prefix(TABLE, {"source": SOURCE, "msg_type": self.msg_type, "archive": self.archive,
                                     "topic": self.topic, "partition": m["partition"]})
        ingested_ms = int(time.time() * 1000)
        for j, ln in enumerate(lines):
            try:
                r = json.loads(ln)
                t, payload = to_ms(r["odeReceivedAt"]), r["asn1"]
            except (ValueError, KeyError, TypeError):
                stats["bad_lines"] += 1
                continue
            if not isinstance(payload, str):
                stats["bad_lines"] += 1
                continue
            if t < oldest_ms:
                stats["older_than_retention"] += 1
                continue
            offset = first + j
            fields = fields_text({"payload": payload, "origin_ip": r.get("originIp"), "offset": offset,
                                  "ingested_ms": ingested_ms})
            self.writer.write_line(f"{prefix} {fields} {t * 1_000_000 + (offset % 1_000_000)}")
            stats["messages"] += 1

    def _keys(self, h: dt.datetime) -> list[str]:
        prefix = (f"{self.archive}/compact/topic.{self.topic}/"
                  f"year={h:%Y}/month={h:%m}/day={h:%d}/hour={h:%H}/")
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
        return [o["Key"] for page in pages for o in page.get("Contents", []) if FILE_RE.search(o["Key"])]

    def _fetch(self, key: str) -> list[str]:
        with self.download_slots:
            body = self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        try:
            return [ln for ln in gzip.decompress(body).decode("utf-8").splitlines() if ln.strip()]
        except (OSError, EOFError, UnicodeDecodeError):   # objects are immutable: retrying would stall the type
            log.error("%s: unreadable object skipped: %s", self.msg_type, key)
            return []

"""InfluxDB 3 access: database setup and a batched line-protocol writer.

A row with the same table, tags and time overwrites the old one, so re-reading data is safe.
Field types are fixed by the first write: floats are written as floats, ints with the `i`
suffix; None fields are left out. New tags and fields can be added later, but a column can't
change between tag and field (InfluxDB rejects the write).
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass

import requests

log = logging.getLogger(__name__)

BATCH_ROWS = 50_000      # rows per request: 36k rows take 7.5 s at 5k per request, 1 s at 50k
MAX_BODY = 8_000_000     # bytes per request; InfluxDB 3 rejects bodies over 10 MB by default
RETRIES = 6
MIN_TIME_NS = 10**17     # 1973 in nanoseconds: a time in a coarser unit is far below it


class InfluxAuthError(RuntimeError):
    """401 / 403: retrying can't help, so the caller should stop."""


@dataclass
class Row:
    table: str
    tags: dict
    fields: dict
    time: int            # nanoseconds since the epoch


def _escape(name) -> str:
    """Escape a table name, a tag key or value, or a field key."""
    return str(name).replace("\\", "\\\\").replace(",", r"\,").replace("=", r"\=").replace(" ", r"\ ")


def _field_value(value):
    """A field value in line protocol; None if it can't be stored (None, NaN, infinity)."""
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        return repr(value)
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def line_prefix(table: str, tags: dict) -> str:
    """Table and tags part of a line; callers writing many rows with the same tags build it once."""
    return _escape(table) + "".join(f",{_escape(key)}={_escape(value)}" for key, value in sorted(tags.items())
                                    if value not in (None, ""))


def fields_text(fields: dict) -> str:
    return ",".join(f"{_escape(key)}={text}" for key, value in fields.items()
                    if (text := _field_value(value)) is not None)


def to_line(row: Row) -> str | None:
    fields = fields_text(row.fields)
    return f"{line_prefix(row.table, row.tags)} {fields} {int(row.time)}" if fields else None


class InfluxClient:
    def __init__(self, url: str, token: str = "", session: requests.Session | None = None):
        self.url = url.rstrip("/")
        self.session = session or requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def wait_ready(self, timeout_s: float = 300, every_s: float = 2) -> None:
        """Wait for InfluxDB to accept connections (it may start after this service)."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                self.session.get(f"{self.url}/health", timeout=5)   # any HTTP answer means it is up
                return
            except (requests.Timeout, requests.ConnectionError):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"InfluxDB not reachable at {self.url}")
                time.sleep(every_s)

    def ensure_database(self, db: str, retention: str) -> None:
        """Create the database, or update its retention if it exists."""
        response = self.session.post(f"{self.url}/api/v3/configure/database",
                                     json={"db": db, "retention_period": retention}, timeout=30)
        if response.status_code == 409:
            response = self.session.put(f"{self.url}/api/v3/configure/database",
                                        json={"db": db, "retention_period": retention}, timeout=30)
        if response.status_code >= 300:
            raise RuntimeError(f"InfluxDB database setup for {db} failed {response.status_code}: "
                               f"{response.text[:300]}")
        log.info("database %s ready, retention %s", db, retention)

    def query(self, db: str, sql: str) -> list[dict]:
        response = self.session.post(f"{self.url}/api/v3/query_sql", json={"db": db, "q": sql, "format": "json"},
                                     timeout=300)
        # a table nothing has been written to yet: 500 from InfluxDB 3.7, 400 from 3.12
        if response.status_code in (400, 500) and "not found" in response.text:
            return []
        if response.status_code in (401, 403):
            raise InfluxAuthError(f"InfluxDB query refused ({response.status_code}): check the token")
        if response.status_code >= 300:
            raise RuntimeError(f"InfluxDB query failed {response.status_code}: {response.text[:300]}")
        return response.json()

    def writer(self, db: str) -> InfluxWriter:
        return InfluxWriter(self, db)


class InfluxWriter:
    """Buffers lines; sends a request at BATCH_ROWS rows or MAX_BODY bytes, whichever comes first.
    Times are nanoseconds, the unit InfluxDB stores, so no caller can lose precision.

    Retries timeouts, dropped connections, 429 and 5xx with backoff (a resent batch just
    overwrites the same rows). A batch InfluxDB rejects (other 4xx) is logged, counted and
    dropped, so one bad batch can't stall the caller forever; 401 / 403 raise InfluxAuthError.
    When retries run out the batch is dropped and the error raised: callers save their progress
    only after a successful flush, so they read that data again."""

    def __init__(self, influx: InfluxClient, db: str):
        self.influx, self.db = influx, db
        self.lines, self.size = [], 0
        self.written = self.rejected_batches = 0
        self.send_s = 0.0                     # total time in write requests, for the ingest timings

    def write(self, row: Row) -> None:
        if row.time < MIN_TIME_NS:           # e.g. milliseconds: InfluxDB would store the row in 1970
            raise ValueError(f"row time {row.time} is not in nanoseconds")
        if line := to_line(row):
            self.write_line(line)

    def write_line(self, line: str) -> None:
        if self.size + len(line) + 1 > MAX_BODY:
            self.flush()
        self.lines.append(line)
        self.size += len(line) + 1
        if len(self.lines) >= BATCH_ROWS:
            self.flush()

    def flush(self) -> None:
        if not self.lines:
            return
        lines, self.lines, self.size = self.lines, [], 0
        started = time.perf_counter()
        try:
            self._send(lines)
        finally:
            self.send_s += time.perf_counter() - started

    def _send(self, lines: list[str]) -> None:
        body, delay = "\n".join(lines).encode(), 1.0
        for _ in range(RETRIES):
            try:
                response = self.influx.session.post(
                    f"{self.influx.url}/api/v3/write_lp", data=body,
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    params={"db": self.db, "precision": "nanosecond"}, timeout=120)
            except (requests.Timeout, requests.ConnectionError):
                response = None
            if response is not None:
                if response.status_code < 300:
                    self.written += len(lines)
                    return
                if response.status_code in (401, 403):
                    raise InfluxAuthError(f"InfluxDB write refused ({response.status_code}): check the token")
                if response.status_code != 429 and response.status_code < 500:
                    self.rejected_batches += 1
                    log.error("InfluxDB rejected a batch of %d rows (%d): %s", len(lines), response.status_code,
                              response.text[:300])
                    return
            time.sleep(delay)
            delay = min(delay * 2, 30)
        raise RuntimeError("InfluxDB write failed after retries")

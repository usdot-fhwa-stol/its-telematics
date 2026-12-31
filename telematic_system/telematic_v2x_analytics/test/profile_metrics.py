"""Profile the metrics service on real messages, to size it before deploying.

  python test/profile_metrics.py <ODE sink .json.gz files> [--workers 4] [--windows 3]

Needs V2X_J2735_SPEC. Runs the real framework, decoder and modules on the first --windows
5-minute windows of the files, at their own receive times (the metrics compare them with the
messages' timestamps); InfluxDB is an in-memory fake. Prints where the time goes
per window (the framework's own log lines), then msg/s with one process and with --workers: the
speed-up should approach --workers when a window holds many different payloads.
Not collected by pytest.
"""

import argparse
import datetime as dt
import gzip
import json
import logging
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from v2x_analytics.codec import MSG_ID_TO_TYPE                                   # noqa: E402
from v2x_analytics.metrics import modules                                        # noqa: E402
from v2x_analytics.metrics.framework import WINDOW_MS, Decoder, MetricsRunner    # noqa: E402
from v2x_analytics.metrics.sites import Sites                                    # noqa: E402

TYPES = {"SensorDataSharingMessage": "SDSM", "MapData": "MAP", "BasicSafetyMessage": "BSM",
         "PersonalSafetyMessage": "PSM", "TravelerInformation": "TIM"}


class FakeInfluxWriter:
    """Counts the rows instead of writing them."""
    rows = rejected_batches = 0

    def write(self, row):
        self.rows += 1

    def flush(self):
        pass


class FakeInfluxClient:
    """Answers the runner's queries from the messages held in memory."""
    def __init__(self, raw):
        self.raw, self.out = raw, FakeInfluxWriter()            # raw: (ms, msg_type, payload), sorted

    def writer(self, db):
        return self.out

    def query(self, db, sql):
        start_ms, end_ms = (int(ns) // 1_000_000 for ns in re.findall(r"to_timestamp_nanos\((\d+)\)", sql))
        if "metrics_progress" in sql:
            return []
        rows = [row for row in self.raw if start_ms <= row[0] < end_ms]
        if "count(*)" in sql:
            windows = Counter(ms // WINDOW_MS * WINDOW_MS for ms, *_ in rows)
            return [{"window_ns": window_ms * 1_000_000, "n_rows": n_rows} for window_ms, n_rows in windows.items()]
        return [{"time_ns": ms * 1_000_000, "source": "ode", "msg_type": msg_type, "payload": payload}
                for ms, msg_type, payload in rows]


def run(raw, workers, now):
    influx = FakeInfluxClient(raw)
    runner = MetricsRunner(influx, "raw", "metrics", modules.get(["all"]), Sites(),
                           Decoder(workers), retention_hours=24)
    runner.decoder.decode([p for _, _, p in raw[:workers * 50]])                 # start the workers first
    started = time.perf_counter()
    stats = runner.cycle(now)
    took = time.perf_counter() - started
    runner.close()
    return stats, took, influx.out.rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--windows", type=int, default=3)
    args = ap.parse_args()

    raw = []
    for rec in (json.loads(line) for f in args.files for line in gzip.open(f, "rt") if line.strip()):
        payload = rec["asn1"]
        name = MSG_ID_TO_TYPE.get(int(payload[2:4], 16), "")                     # short frames: id in byte 2
        received = dt.datetime.fromisoformat(rec["odeReceivedAt"].replace("Z", "+00:00"))
        raw.append((int(received.timestamp() * 1000), TYPES.get(name, name), payload))
    raw.sort()
    now = raw[0][0] // WINDOW_MS * WINDOW_MS + args.windows * WINDOW_MS
    raw = [r for r in raw if r[0] < now]
    print(f"{len(raw)} messages ({len({p for _, _, p in raw})} different) in {args.windows} windows")

    _, single, _ = run(raw, 1, now)
    logging.basicConfig(level="INFO", format="%(message)s")
    stats, took, rows = run(raw, args.workers, now)
    print(f"{stats}; {rows} rows written")
    print(f"1 process {len(raw) / single:,.0f} msg/s; {args.workers} processes {len(raw) / took:,.0f} msg/s, "
          f"speed-up {single / took:.1f} of {args.workers}")

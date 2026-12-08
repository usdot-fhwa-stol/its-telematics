"""Profile one ODE S3 ingest poll on synthetic data, to catch bottlenecks before deploying.

  python test/profile_ingest.py                       # 200 files x 500 messages, 0.2 s S3 latency
  python test/profile_ingest.py --latency 0 --top 15  # CPU only: our parsing and line building
  python test/profile_ingest.py --top 0               # timing without the profiler's overhead

Uses the real ingestor and Writer; S3 and InfluxDB are in-memory fakes, S3 with a fixed delay
per download. Prints msg/s, the peak number of concurrent downloads (should reach --workers),
and the top functions by own time. Not collected by pytest.
"""

import argparse
import cProfile
import datetime as dt
import gzip
import json
import pstats
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from v2x_analytics.influx import Influx                                         # noqa: E402
from v2x_analytics.ingest.ode_s3 import FairSlots, OdeS3Ingestor, State, state_file  # noqa: E402

ARCHIVE, TOPIC = "arch", "OdeSdsmJson"
PAYLOAD = "0029" + "ab" * 300          # about the size of an SDSM MessageFrame in hex


class S3:
    def __init__(self, hour, files, per_file, latency):
        self.latency, self.active, self.peak, self.lock = latency, 0, 0, threading.Lock()
        prefix = (f"{ARCHIVE}/compact/topic.{TOPIC}/year={hour:%Y}/month={hour:%m}/day={hour:%d}/"
                  f"hour={hour:%H}/")
        t = hour.isoformat().replace("+00:00", "Z")
        body = gzip.compress("\n".join(json.dumps({"asn1": PAYLOAD, "odeReceivedAt": t, "originIp": "10.0.0.1"})
                                       for _ in range(per_file)).encode())
        self.objects = {f"{prefix}topic.{TOPIC}+0+{i * per_file}.json.gz": body for i in range(files)}

    def get_paginator(self, _):
        keys = list(self.objects)

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in keys if k.startswith(Prefix)]}
        return P()

    def get_object(self, Bucket, Key):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.latency)
        with self.lock:
            self.active -= 1
        body = self.objects[Key]
        return {"Body": type("B", (), {"read": lambda _: body})()}


class Session:
    headers = {}

    def post(self, url, **kw):
        return type("R", (), {"status_code": 204, "text": ""})()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", type=int, default=200)
    ap.add_argument("--per-file", type=int, default=500)
    ap.add_argument("--latency", type=float, default=0.2, help="seconds per S3 download")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    s3 = S3(hour, a.files, a.per_file, a.latency)
    writer = Influx("http://fake", session=Session()).writer("raw", "nanosecond")
    with tempfile.TemporaryDirectory() as d:
        ing = OdeS3Ingestor(s3, ThreadPoolExecutor(a.workers), writer, "bucket", ARCHIVE, "SDSM", 72,
                            State(state_file(Path(d), ARCHIVE, "SDSM")), FairSlots(a.workers),
                            in_flight=2 * a.workers)
        prof = cProfile.Profile()
        t0 = time.perf_counter()
        if a.top:
            prof.enable()
        stats = ing.poll(now)
        prof.disable()
        took = time.perf_counter() - t0
        ing.pool.shutdown()

    n = stats.get("messages", 0)
    floor = a.files * a.latency / a.workers
    print(f"{n} messages from {stats.get('files', 0)} files in {took:.2f} s: {n / took:,.0f} msg/s")
    print(f"peak concurrent downloads {s3.peak} of {a.workers}; S3 latency alone needs {floor:.2f} s")
    print(f"InfluxDB write requests {writer.send_s:.2f} s")
    if a.top:          # own time in the parsing thread; download threads only sleep in the fake
        pstats.Stats(prof).sort_stats("tottime").print_stats(a.top)


if __name__ == "__main__":
    main()

"""Profile one S3 ingest poll (ODE layout) on synthetic data, to catch bottlenecks before deploying.

  python test/profile_ingest.py                       # 200 files x 500 messages, 0.2 s S3 latency
  python test/profile_ingest.py --latency 0 --top 15  # CPU only: our parsing and line building
  python test/profile_ingest.py --top 0               # timing without the profiler's overhead

Uses the real ingestor and InfluxWriter; S3 and InfluxDB are in-memory fakes, S3 with a fixed delay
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

from v2x_analytics.common.influx import InfluxClient                        # noqa: E402
from v2x_analytics.ingest.layouts.ode import OdeLayout                      # noqa: E402
from v2x_analytics.ingest.s3 import FairSlots, ReadProgress, S3Ingestor     # noqa: E402

ARCHIVE, TOPIC = "arch", "OdeSdsmJson"
PAYLOAD = "0029" + "ab" * 300          # about the size of an SDSM MessageFrame in hex


class FakeS3Client:
    """Stands in for the boto3 S3 client: files held in memory, each download takes `latency`
    seconds, and `peak` records how many downloads ran at once."""

    def __init__(self, hour, files, per_file, latency):
        self.latency, self.active, self.peak, self.lock = latency, 0, 0, threading.Lock()
        prefix = (f"{ARCHIVE}/compact/topic.{TOPIC}/year={hour:%Y}/month={hour:%m}/day={hour:%d}/"
                  f"hour={hour:%H}/")
        received_at = hour.isoformat().replace("+00:00", "Z")
        record = json.dumps({"asn1": PAYLOAD, "odeReceivedAt": received_at, "originIp": "10.0.0.1"})
        body = gzip.compress("\n".join([record] * per_file).encode())
        self.objects = {f"{prefix}topic.{TOPIC}+0+{i * per_file}.json.gz": body for i in range(files)}

    def get_paginator(self, _):
        keys = list(self.objects)

        class Paginator:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": key} for key in keys if key.startswith(Prefix)]}
        return Paginator()

    def get_object(self, Bucket, Key):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.latency)
        with self.lock:
            self.active -= 1
        body = self.objects[Key]

        class Body:
            def read(self):
                return body
        return {"Body": Body()}


class FakeInfluxSession:
    """Stands in for the HTTP session InfluxClient writes through: accepts every write, so the
    profile needs no running InfluxDB."""
    headers = {}

    class Accepted:
        status_code, text = 204, ""

    def post(self, url, **kwargs):
        return self.Accepted()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=200)
    parser.add_argument("--per-file", type=int, default=500)
    parser.add_argument("--latency", type=float, default=0.2, help="seconds per S3 download")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    s3 = FakeS3Client(hour, args.files, args.per_file, args.latency)
    writer = InfluxClient("http://fake", session=FakeInfluxSession()).writer("raw", "nanosecond")
    with tempfile.TemporaryDirectory() as state_dir:
        layout = OdeLayout(ARCHIVE, "SDSM")
        ingestor = S3Ingestor(s3, ThreadPoolExecutor(args.workers), writer, "bucket", layout, 72,
                              ReadProgress(Path(state_dir) / layout.progress_file),
                              FairSlots(args.workers), in_flight=2 * args.workers)
        profiler = cProfile.Profile()
        started = time.perf_counter()
        if args.top:
            profiler.enable()
        stats = ingestor.poll(now)
        profiler.disable()
        took = time.perf_counter() - started
        ingestor.pool.shutdown()

    messages = stats.get("messages", 0)
    download_floor = args.files * args.latency / args.workers
    print(f"{messages} messages from {stats.get('files', 0)} files in {took:.2f} s: {messages / took:,.0f} msg/s")
    print(f"peak concurrent downloads {s3.peak} of {args.workers}; S3 latency alone needs {download_floor:.2f} s")
    print(f"InfluxDB write requests {writer.send_s:.2f} s")
    if args.top:       # own time in the parsing thread; download threads only sleep in the fake
        pstats.Stats(profiler).sort_stats("tottime").print_stats(args.top)


if __name__ == "__main__":
    main()

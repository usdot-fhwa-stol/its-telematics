"""Ingest service: create the raw database, then poll each configured source.

  python -m v2x_analytics.ingest            # run until stopped, every V2X_INGEST_POLL_INTERVAL seconds
  python -m v2x_analytics.ingest --once     # one poll per stream, then exit

The S3 source reads the bucket through the layout named by V2X_S3_LAYOUT (see layouts/), which
splits it into streams: for the ODE, one per message type. Each stream runs in its own thread,
with its own writer and progress file, so a long backfill or an error in one stream doesn't
hold up the others. A failed poll is logged and
retried at the next poll; an InfluxDB auth error stops the service (exit 1), as retrying can't
fix it. SIGTERM (docker stop) stops between file batches; an unfinished hour is read again on
the next start.

AWS credentials come from the standard AWS SDK chain (environment, AWS profile, instance role).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..common.config import Settings, duration_hours
from ..common.influx import InfluxClient, InfluxAuthError
from .layouts import LAYOUTS
from .s3 import FairSlots, ReadProgress, S3Ingestor

log = logging.getLogger("v2x_analytics.ingest")
SOURCES = {"s3"}


def run(ingestor, interval_s: float, once: bool, stop: threading.Event, failed: threading.Event) -> None:
    """Poll one ingestor until stopped; errors are logged, not raised, so other streams keep going."""
    while not stop.is_set():
        started = time.time()
        try:
            stats = ingestor.poll()
            log.info("%s: %s", ingestor.name, stats or "no new files")
        except InfluxAuthError as error:
            log.critical("%s: %s; stopping", ingestor.name, error)
            failed.set()
            stop.set()
            return
        except Exception:
            log.exception("%s: poll failed, retrying in %.0f s", ingestor.name, interval_s)
            if once:
                failed.set()                       # so --once works as a smoke check
        if once:
            return
        stop.wait(max(0.0, interval_s - (time.time() - started)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("V2X_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")

    cfg = Settings()
    sources = {s.strip().lower() for s in os.environ.get("V2X_INGEST_SOURCES", "s3").split(",") if s.strip()}
    if unknown := sources - SOURCES:
        raise SystemExit(f"unsupported V2X_INGEST_SOURCES {sorted(unknown)}; supported: {sorted(SOURCES)}")
    if cfg.s3_layout not in LAYOUTS:
        raise SystemExit(f"unsupported V2X_S3_LAYOUT {cfg.s3_layout!r}; supported: {sorted(LAYOUTS)}")
    layouts = LAYOUTS[cfg.s3_layout](cfg)          # wrong settings fail here, before anything starts

    influx = InfluxClient(cfg.influx_url, cfg.influx_token)
    influx.wait_ready()
    influx.ensure_database(cfg.raw_db, cfg.raw_retention)

    import boto3                                   # only needed by the S3 source
    from botocore.config import Config
    # V2X_INGEST_WORKERS caps the downloads on the host however many streams run; listing calls
    # aren't capped (one per stream at a time), hence the extra connections.
    slots = FairSlots(cfg.workers)
    s3 = boto3.client("s3", config=Config(max_pool_connections=cfg.workers + len(layouts)))  # thread-safe
    state_dir = Path(cfg.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    retention_h = duration_hours(cfg.raw_retention)
    stop, failed = threading.Event(), threading.Event()
    # own InfluxDB session per stream: requests.Session isn't guaranteed thread-safe.
    # nanosecond: the time carries each record's number below the millisecond (see s3.py)
    ingestors = [S3Ingestor(s3, ThreadPoolExecutor(max_workers=cfg.workers),
                            InfluxClient(cfg.influx_url, cfg.influx_token).writer(cfg.raw_db, "nanosecond"),
                            cfg.s3_bucket, layout, retention_h,
                            ReadProgress(state_dir / layout.progress_file), slots, stop=stop,
                            in_flight=2 * cfg.workers)
                 for layout in layouts]
    log.info("S3 ingest: s3://%s/%s, layout %s, streams %s", cfg.s3_bucket, cfg.s3_archive, cfg.s3_layout,
             ",".join(layout.name for layout in layouts))

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    threads = [threading.Thread(target=run, args=(ingestor, cfg.poll_interval_s, args.once, stop, failed),
                                name=ingestor.name) for ingestor in ingestors]
    for thread in threads:
        thread.start()
    for thread in threads:
        while thread.is_alive():
            thread.join(1)                         # short waits, so the main thread handles signals
    sys.exit(1 if failed.is_set() else 0)


if __name__ == "__main__":
    main()

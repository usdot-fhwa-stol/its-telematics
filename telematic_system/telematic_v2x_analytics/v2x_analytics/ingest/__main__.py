"""Ingest service: create the raw database, then poll each configured source.

  python -m v2x_analytics.ingest            # run until stopped, every V2X_INGEST_POLL_INTERVAL seconds
  python -m v2x_analytics.ingest --once     # one poll per message type, then exit

Each message type runs in its own thread, with its own writer and state file, so a long
backfill or an error in one type doesn't hold up the others. A failed poll is logged and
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
from .ode_s3 import FairSlots, OdeS3Ingestor, ReadProgress, state_file, topics_for

log = logging.getLogger("v2x_analytics.ingest")
SOURCES = {"s3"}


def run(ingestor, interval_s: float, once: bool, stop: threading.Event, failed: threading.Event) -> None:
    """Poll one ingestor until stopped; errors are logged, not raised, so other types keep going."""
    while not stop.is_set():
        t0 = time.time()
        try:
            stats = ingestor.poll()
            log.info("%s: %s", ingestor.msg_type, stats or "no new files")
        except InfluxAuthError as e:
            log.critical("%s: %s; stopping", ingestor.msg_type, e)
            failed.set()
            stop.set()
            return
        except Exception:
            log.exception("%s: poll failed, retrying in %.0f s", ingestor.msg_type, interval_s)
            if once:
                failed.set()                       # so --once works as a smoke check
        if once:
            return
        stop.wait(max(0.0, interval_s - (time.time() - t0)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    args = ap.parse_args()
    logging.basicConfig(level=os.environ.get("V2X_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")

    cfg = Settings()
    sources = {s.strip().lower() for s in os.environ.get("V2X_INGEST_SOURCES", "s3").split(",") if s.strip()}
    if unknown := sources - SOURCES:
        raise SystemExit(f"unsupported V2X_INGEST_SOURCES {sorted(unknown)}; supported: {sorted(SOURCES)}")
    topics_for(cfg.msg_types)                      # unknown types fail here, with the supported list

    influx = InfluxClient(cfg.influx_url, cfg.influx_token)
    influx.wait_ready()
    influx.ensure_database(cfg.raw_db, cfg.raw_retention)

    import boto3                                   # only needed by the S3 source
    from botocore.config import Config
    types = cfg.msg_types
    # V2X_INGEST_WORKERS caps the downloads on the host however many types run; listing calls
    # aren't capped (one per type at a time), hence the extra connections.
    slots = FairSlots(cfg.workers)
    s3 = boto3.client("s3", config=Config(max_pool_connections=cfg.workers + len(types)))  # thread-safe
    state_dir = Path(cfg.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    retention_h = duration_hours(cfg.raw_retention)
    stop, failed = threading.Event(), threading.Event()
    # own InfluxDB session per type: requests.Session isn't guaranteed thread-safe
    ingestors = [OdeS3Ingestor(s3, ThreadPoolExecutor(max_workers=cfg.workers),
                               InfluxClient(cfg.influx_url, cfg.influx_token).writer(cfg.raw_db, "nanosecond"),
                               cfg.s3_bucket, cfg.s3_archive, t, retention_h,
                               ReadProgress(state_file(state_dir, cfg.s3_archive, t)), slots, stop=stop,
                               in_flight=2 * cfg.workers)
                 for t in types]
    log.info("ODE S3 ingest: s3://%s/%s, types %s", cfg.s3_bucket, cfg.s3_archive, ",".join(types))

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    threads = [threading.Thread(target=run, args=(i, cfg.poll_interval_s, args.once, stop, failed),
                                name=i.msg_type) for i in ingestors]
    for t in threads:
        t.start()
    for t in threads:
        while t.is_alive():
            t.join(1)                              # short waits, so the main thread handles signals
    sys.exit(1 if failed.is_set() else 0)


if __name__ == "__main__":
    main()

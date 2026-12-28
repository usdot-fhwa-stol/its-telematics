"""Metrics service: compute the metric modules' results from the raw messages.

  python -m v2x_analytics.metrics            # run until stopped, every V2X_METRICS_POLL_INTERVAL seconds
  python -m v2x_analytics.metrics --once     # one pass over the raw retention, then exit

The first run computes the whole raw retention; after that only windows with new raw rows. A
failed pass is logged and retried at the next one; an InfluxDB auth error or a lost decode
worker stops the service (Docker restarts it).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures.process import BrokenProcessPool

from ..common.config import Settings, duration_hours
from ..common.influx import InfluxClient, InfluxAuthError
from . import modules
from .framework import Decoder, MetricsRunner
from .sites import Sites

log = logging.getLogger("v2x_analytics.metrics")


def run(runner: MetricsRunner, interval_s: float, once: bool, stop: threading.Event) -> bool:
    """Run passes until stopped. Returns True if it failed: a failed pass is logged and the next
    one retries; only an error that a retry can't fix ends the loop."""
    failed = False
    while not stop.is_set():
        started = time.time()
        try:
            stats = runner.cycle()
            if stats["windows"]:
                log.info("pass: %s in %.1f s", stats, time.time() - started)
        except (InfluxAuthError, BrokenProcessPool) as error:    # a pool that lost a worker stays broken: restart
            log.critical("%s; stopping", error)
            return True
        except Exception:
            log.exception("pass failed, retrying in %.0f s", interval_s)
            failed = once                                        # so --once works as a smoke check
        if once:
            break
        stop.wait(max(0.0, interval_s - (time.time() - started)))
    return failed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="one pass and exit")
    args = ap.parse_args()
    logging.basicConfig(level=os.environ.get("V2X_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")

    cfg = Settings()
    chosen = modules.get(cfg.metrics_modules)          # unknown names fail here, with the available list
    influx = InfluxClient(cfg.influx_url, cfg.influx_token)
    influx.wait_ready()
    influx.ensure_database(cfg.metrics_db, cfg.metrics_retention)
    stop = threading.Event()
    runner = MetricsRunner(influx, cfg.raw_db, cfg.metrics_db, chosen, Sites(cfg.sites_file),
                           Decoder(cfg.metrics_workers), duration_hours(cfg.raw_retention), stop)
    log.info("metrics: modules %s, %d decode workers", ",".join(m.name for m in chosen), cfg.metrics_workers)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    failed = run(runner, cfg.metrics_poll_interval_s, args.once, stop)
    runner.close()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

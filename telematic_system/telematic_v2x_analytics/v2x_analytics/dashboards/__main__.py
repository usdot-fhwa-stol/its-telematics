"""Build the dashboards of all query packs and publish them to Grafana.

  python -m v2x_analytics.dashboards              # publish (V2X_GRAFANA_URL, _USER, _PASSWORD)
  python -m v2x_analytics.dashboards --out DIR    # only write the dashboard JSON files
"""

import argparse
import json
import logging
import os
from pathlib import Path

from ..common.config import Settings
from .builder import build_all
from .publish import Grafana, publish


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="write the JSON files here and don't publish")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("V2X_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

    dashboards = build_all()
    if args.out:
        Path(args.out).mkdir(parents=True, exist_ok=True)
        for uid, dashboard in dashboards.items():
            (Path(args.out) / f"{uid}.json").write_text(json.dumps(dashboard, indent=1), encoding="utf-8")
        print(f"{len(dashboards)} dashboards written to {args.out}")
    else:
        cfg = Settings()
        grafana = Grafana(cfg.grafana_url, cfg.grafana_user, cfg.grafana_password)
        grafana.wait_ready()
        publish(grafana, dashboards, cfg.influx_url, cfg.influx_token, cfg.metrics_db)


if __name__ == "__main__":
    main()

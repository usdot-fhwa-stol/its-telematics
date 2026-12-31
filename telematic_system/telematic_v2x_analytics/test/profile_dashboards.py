"""Time every dashboard query on the real metrics database, to catch a slow panel before users do.

  python test/profile_dashboards.py [--hours 48]

Uses V2X_INFLUX_URL, V2X_INFLUX_TOKEN(_FILE) and V2X_METRICS_DB. Runs each filter and panel query
of every query pack over the last --hours (the dashboards' default range is 2 days) with all
filters on All, and prints its time and row count, slowest first. Not collected by pytest.
"""

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from v2x_analytics.common.config import Settings             # noqa: E402
from v2x_analytics.common.influx import InfluxClient         # noqa: E402
from v2x_analytics.dashboards.builder import build_all       # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=int, default=48)
    args = ap.parse_args()
    cfg = Settings()
    influx = InfluxClient(cfg.influx_url, cfg.influx_token)
    now = int(time.time())
    bin_s = max(1, args.hours * 3600 // 1000)                # Grafana asks for about 1000 points

    def sql_time(epoch_s: int) -> str:
        return time.strftime("cast('%Y-%m-%dT%H:%M:%SZ' as timestamp)", time.gmtime(epoch_s))

    def as_grafana_sends(sql: str) -> str:
        """The query with Grafana's variables filled in: every filter on All, the last --hours."""
        sql = re.sub(r"\w+ IN \(\$\{\w+:sqlstring\}\)", "true", sql)
        sql = re.sub(r"\$__dateBin\((\w+)\)", rf"date_bin(interval '{bin_s} second', \1)", sql)
        return sql.replace("$__timeFrom", sql_time(now - args.hours * 3600)).replace("$__timeTo", sql_time(now)) \
                  .replace("$__interval_ms", str(bin_s * 1000))

    results = []
    for dashboard in build_all().values():
        queries = [(f"filter {variable['name']}", variable["query"]["query"])
                   for variable in dashboard["templating"]["list"]]
        queries += [(panel["title"], panel["targets"][0]["rawSql"])
                    for panel in dashboard["panels"] if panel["type"] != "row"]
        for name, sql in queries:
            started = time.perf_counter()
            rows = influx.query(cfg.metrics_db, as_grafana_sends(sql))
            results.append((time.perf_counter() - started, dashboard["title"], name, len(rows)))
    for took, title, name, n_rows in sorted(results, reverse=True):
        print(f"{took:7.2f} s  {n_rows:>8,} rows  {title}: {name}")

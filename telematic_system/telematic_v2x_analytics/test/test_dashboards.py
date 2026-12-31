import pytest
import requests

from v2x_analytics.dashboards.__main__ import main
from v2x_analytics.dashboards.builder import build_all, dashboard, panel
from v2x_analytics.dashboards.publish import Grafana, publish


def pack(tmp_path, panels):
    (tmp_path / "dashboard.yaml").write_text("title: My metric\ntable: my_table\n")
    for name, text in panels.items():
        f = tmp_path / name
        f.parent.mkdir(exist_ok=True)
        f.write_text(text)
    return tmp_path


def test_pack_becomes_a_dashboard_with_sections_and_shared_filters(tmp_path):
    d = dashboard(pack(tmp_path, {
        "10_first_part/10_per_minute.sql": "SELECT time, n FROM my_table WHERE $filters",
        "10_first_part/20_b.sql": "-- title: By site | type: table | unit: s | w: 8 | h: 4\nSELECT site FROM my_table WHERE $filters",
        "10_first_part/30_wide.sql": "-- w: 16\nSELECT time, n FROM my_table WHERE $filters",
        "20_second/10_c.sql": "SELECT time, n FROM my_table WHERE $filters"}))
    assert (d["uid"], d["title"]) == ("v2x-my-metric", "My metric")
    assert [(p["type"], p["title"], p["gridPos"]) for p in d["panels"]] == [
        ("row", "First part", {"w": 24, "h": 1, "x": 0, "y": 0}),
        ("timeseries", "Per minute", {"w": 12, "h": 8, "x": 0, "y": 1}),
        ("table", "By site", {"w": 8, "h": 4, "x": 12, "y": 1}),
        ("timeseries", "Wide", {"w": 16, "h": 8, "x": 0, "y": 9}),            # didn't fit: next line
        ("row", "Second", {"w": 24, "h": 1, "x": 0, "y": 17}),
        ("timeseries", "C", {"w": 12, "h": 8, "x": 0, "y": 18})]
    by_site = d["panels"][2]
    assert by_site["fieldConfig"]["defaults"]["unit"] == "s"
    assert {"matcher": {"id": "byName", "options": "site"},              # the unit is not for a tag column
            "properties": [{"id": "unit", "value": "string"}]} in by_site["fieldConfig"]["overrides"]
    assert by_site["targets"][0]["format"] == "table"
    assert by_site["targets"][0]["rawSql"] == (
        "SELECT site FROM my_table WHERE time >= $__timeFrom AND time < $__timeTo AND source IN (${source:sqlstring})"
        " AND site IN (${site:sqlstring}) AND msg_type IN (${msg_type:sqlstring})")
    assert d["panels"][1]["targets"][0]["format"] == "time_series"
    # each filter lists the values left by the filters before it
    assert [(v["name"], v["query"]["query"].split("WHERE ")[1]) for v in d["templating"]["list"]] == [
        ("source", "time >= $__timeFrom AND time < $__timeTo ORDER BY 1"),
        ("site", "time >= $__timeFrom AND time < $__timeTo AND source IN (${source:sqlstring}) ORDER BY 1"),
        ("msg_type", "time >= $__timeFrom AND time < $__timeTo AND source IN (${source:sqlstring})"
                     " AND site IN (${site:sqlstring}) ORDER BY 1")]
    assert all("FROM my_table" in v["query"]["query"] for v in d["templating"]["list"])


def test_panels_can_share_steps_with_include(tmp_path):
    d = dashboard(pack(tmp_path, {
        "10_a/_steps.sql": "steps AS (SELECT time, n FROM my_table WHERE $filters)",
        "10_a/10_first.sql": "WITH\n$include(_steps.sql)\nSELECT time AS time, n AS n FROM steps"}))
    assert [p["title"] for p in d["panels"]] == ["A", "First"]                   # _steps.sql is not a panel
    assert d["panels"][1]["targets"][0]["rawSql"].startswith(
        "WITH\nsteps AS (SELECT time, n FROM my_table WHERE time >= $__timeFrom")


def test_pack_can_add_its_own_filters(tmp_path):
    pack(tmp_path, {"10_VRUs/10_a.sql": "SELECT time, n FROM my_table WHERE $site_filters"})
    (tmp_path / "dashboard.yaml").write_text("title: My metric\ntable: my_table\nfilters: {kind: Object subtype}\n")
    d = dashboard(tmp_path)
    assert d["panels"][0]["title"] == "VRUs"                                  # capitals in a folder name are kept
    assert d["panels"][1]["targets"][0]["rawSql"].endswith(
        "AND site IN (${site:sqlstring}) AND kind IN (${kind:sqlstring})")
    kind = d["templating"]["list"][-1]
    assert (kind["name"], kind["label"], kind["includeAll"]) == ("kind", "Object subtype", True)
    assert kind["query"]["query"].endswith("AND msg_type IN (${msg_type:sqlstring}) ORDER BY 1")
    (tmp_path / "dashboard.yaml").write_text("title: My metric\ntable: my_table\nfilters: {site: Place}\n")
    with pytest.raises(ValueError, match="on every dashboard already"):
        dashboard(tmp_path)


def test_panel_mistakes_are_reported_with_the_file(tmp_path):
    f = tmp_path / "10_a.sql"
    f.write_text("-- titel: A\nSELECT 1 FROM t WHERE $filters")
    with pytest.raises(ValueError, match=r"10_a.sql.*unknown panel settings \['titel'\]"):
        panel(f)
    f.write_text("-- title: Up | down\nSELECT 1 FROM t WHERE $filters")
    with pytest.raises(ValueError, match="10_a.sql.*first line must be settings"):
        panel(f)
    f.write_text("﻿-- title: A\nSELECT 1 FROM t WHERE $filters", encoding="utf-8")   # saved with a BOM
    assert panel(f)["title"] == "A"
    f.write_text("SELECT 1 FROM t")
    with pytest.raises(ValueError, match=r"10_a.sql.*needs \$filters"):
        panel(f)
    f.write_text("SELECT n / $__interval_ms / 2 FROM t WHERE $filters")
    with pytest.raises(ValueError, match="10_a.sql.*between two '/'"):
        panel(f)


def test_panel_types_use_the_result_columns(tmp_path):
    f = tmp_path / "10_a.sql"
    f.write_text("WITH b AS (SELECT CAST(x AS DOUBLE) AS inner_col FROM t WHERE $site_filters)\n"
                 'SELECT time AS time, v AS rate, 10 AS nominal_rate, n AS "limited" FROM b')
    ts = panel(f)
    assert [o["matcher"]["options"] for o in ts["fieldConfig"]["overrides"]] == ["nominal_rate"]    # reference line
    assert ts["targets"][0]["rawSql"].endswith(
        "WHERE time >= $__timeFrom AND time < $__timeTo AND source IN (${source:sqlstring})"
        ' AND site IN (${site:sqlstring}))\nSELECT time AS time, v AS rate, 10 AS nominal_rate, n AS "limited" FROM b')
    f.write_text("-- type: stackedbars\nSELECT kind AS kind, a AS good, b AS other FROM t WHERE $filters")
    bars = panel(f)
    assert (bars["type"], bars["options"]["xField"]) == ("barchart", "kind")
    assert [o["matcher"]["options"] for o in bars["fieldConfig"]["overrides"]][:2] == ["good", "other"]
    f.write_text("-- type: barchart\nSELECT bin AS bin, n AS messages FROM t WHERE $filters")
    assert panel(f)["options"]["xField"] == "bin"
    for unit, decimals in (("ms", [1]), ("none", [])):               # text values are shown as written
        f.write_text(f"-- type: stats | unit: {unit}\nSELECT a AS stat, b AS value, 1 AS ord FROM t WHERE $filters")
        value_column = panel(f)["fieldConfig"]["overrides"][1]["properties"]
        assert [p["value"] for p in value_column if p["id"] == "decimals"] == decimals
    f.write_text("-- type: barchart\nSELECT kind, count(*) FROM t WHERE $filters")
    with pytest.raises(ValueError, match="10_a.sql.*named with AS"):
        panel(f)


def test_shipped_packs_build():
    built = build_all()
    assert {"v2x-example", "v2x-message-delivery", "v2x-latency"} <= set(built)
    assert all(p["type"] == "row" or p["targets"][0]["rawSql"] for d in built.values() for p in d["panels"])
    # `multi` in dashboard.yaml: the filters with All; the others, and source everywhere, take one value
    with_all = {uid: [v["name"] for v in d["templating"]["list"] if v["includeAll"]] for uid, d in built.items()}
    assert with_all == {"v2x-example": ["site", "msg_type"], "v2x-message-delivery": ["site", "msg_type"],
                        "v2x-latency": ["msg_type"]}
    # a series named by a '...' AS value is a reference line too
    rate = built["v2x-message-delivery"]["panels"][1]
    assert [o["matcher"]["options"] for o in rate["fieldConfig"]["overrides"]] == ["nominal"]


def test_two_packs_with_the_same_title_are_refused(tmp_path):
    for name in "ab":
        (tmp_path / name).mkdir()
        pack(tmp_path / name, {})
    with pytest.raises(ValueError, match="already exists"):
        build_all(tmp_path)
    (tmp_path / "a" / "dashboard.yaml").write_text(f"title: {'long ' * 8}\ntable: t\n")
    with pytest.raises(ValueError, match="too long"):
        build_all(tmp_path)


class FakeResponse:
    """A requests.Response stand-in: status 200 with the given JSON body, unless changed."""

    def __init__(self, body):
        self.status_code, self.text, self.body = 200, "", body

    def json(self):
        return self.body


class FakeGrafana:
    """A requests.Session stand-in: records the calls; `existing` are dashboard uids already in the folder,
    `health` the answers to the next health checks (a status, or an error to raise)."""

    def __init__(self, existing=(), has_datasource=False, health=()):
        self.calls, self.existing, self.has_datasource, self.headers = [], existing, has_datasource, {}
        self.health = list(health)

    def get(self, url, timeout):
        answer = self.health.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = FakeResponse({})
        response.status_code = answer
        return response

    def request(self, method, url, timeout, **request_args):
        path = url.removeprefix("http://grafana")
        self.calls.append((method, path, request_args.get("json") or request_args.get("params")))
        response = FakeResponse([{"uid": uid} for uid in self.existing])
        if (method, path) == ("PUT", "/api/datasources/uid/v2x-metrics") and not self.has_datasource:
            response.status_code = 404
        if (method, path) == ("POST", "/api/folders"):
            response.status_code = 412                           # the folder exists
        if path == "/api/broken":
            response.status_code, response.text = 500, "boom"
        return response


def test_publish_sends_datasource_folder_and_dashboards_and_removes_stale_ones():
    fake = FakeGrafana(existing=["v2x-a", "v2x-gone", "my-copy"])
    publish(Grafana("http://grafana/", "admin", "pw", fake), {"v2x-a": {"uid": "v2x-a"}}, "http://influx:8181", "tok", "db")
    assert fake.auth == ("admin", "pw")
    assert [(m, p) for m, p, _ in fake.calls] == [
        ("PUT", "/api/datasources/uid/v2x-metrics"), ("POST", "/api/datasources"), ("POST", "/api/folders"),
        ("POST", "/api/dashboards/db"), ("GET", "/api/search"), ("DELETE", "/api/dashboards/uid/v2x-gone")]
    ds = fake.calls[1][2]
    assert (ds["uid"], ds["url"], ds["jsonData"]["dbName"], ds["secureJsonData"]) == (
        "v2x-metrics", "http://influx:8181", "db", {"token": "tok"})
    assert fake.calls[3][2] == {"dashboard": {"uid": "v2x-a"}, "folderUid": "v2x-analytics", "overwrite": True}
    assert fake.calls[4][2] == {"folderUIDs": "v2x-analytics", "type": "dash-db"}     # stale ones: this folder only
    assert fake.headers == {"X-Grafana-Org-Id": "1"}


def test_publish_updates_an_existing_datasource_and_reports_grafana_errors():
    fake = FakeGrafana(has_datasource=True)
    grafana = Grafana("http://grafana", "admin", "pw", fake)
    publish(grafana, {}, "http://influx:8181", "tok", "db")
    assert ("POST", "/api/datasources") not in [(m, p) for m, p, _ in fake.calls]
    with pytest.raises(RuntimeError, match="GET /api/broken failed 500: boom"):
        grafana.call("GET", "/api/broken")


def test_wait_ready_retries_until_grafana_answers_and_gives_up_at_the_timeout():
    fake = FakeGrafana(health=[requests.ConnectionError(), 503, 200, 503])
    grafana = Grafana("http://grafana", "admin", "pw", fake)
    grafana.wait_ready(timeout_s=60, every_s=0)
    assert fake.health == [503]                                  # stopped at the first 200
    with pytest.raises(RuntimeError, match="Grafana not ready at http://grafana"):
        grafana.wait_ready(timeout_s=0, every_s=0)


def test_out_option_writes_the_dashboard_files_without_publishing(tmp_path):
    main(["--out", str(tmp_path)])
    assert sorted(file.stem for file in tmp_path.glob("*.json")) == sorted(build_all())

"""Dashboard builder: turns query packs into Grafana dashboards, so a metric's dashboard is a
folder of SQL files next to its code.

A pack is a folder with a dashboard.yaml (`title`; `table`: where the filters get their values;
optional `multi: [site, msg_type]`: the filters that take several values and All; optional
`filters: {column: Label}`: filters of this dashboard only, on tag columns of its table) and
one sub-folder per section, holding one .sql file per panel:

  <pack>/dashboard.yaml
  <pack>/<NN_section>/<NN_panel>.sql        NN gives the order

A panel file may start with a settings comment; each setting is optional:
  -- title: Messages per minute | type: timeseries | unit: short | w: 12 | h: 8
`type` is one of the panel types in panels.py, `unit` a Grafana unit, `w` a width out of 24.
In the SQL, $filters stands for the dashboard's time range and its Source, Site and Message type
filters; $site_filters leaves the message type out, for tables that hold one type's results.
Both include the pack's own filters. $include(_steps.sql) stands for the text of that file in the
panel's folder, for steps that panels share; a file whose name starts with _ is not a panel.
What dashboards share (filters, datasource, time range, refresh, layout) is set here only.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from . import panels

ROOT = Path(__file__).resolve().parents[1]          # v2x_analytics/: packs are found anywhere below it
DATASOURCE = {"type": "influxdb", "uid": "v2x-metrics"}
FILTERS = {"source": "Source", "site": "Site", "msg_type": "Message type"}     # each narrows the next
TIME = "time >= $__timeFrom AND time < $__timeTo"
DEFAULTS = {"type": "timeseries", "unit": "short", "w": 12, "h": 8}


def _where(filters) -> str:
    # sqlstring: quoted and SQL-escaped; IN, so a filter changed to multi-value in Grafana still works
    return TIME + "".join(f" AND {column} IN (${{{column}:sqlstring}})" for column in filters)


def _title(path: Path) -> str:
    title = re.sub(r"^\d+_", "", path.stem).replace("_", " ")
    return title[:1].upper() + title[1:]             # the rest as written, so 20_VRUs stays VRUs


def _target(sql: str, result_format: str = "table") -> dict:
    return {"refId": "A", "datasource": DATASOURCE, "rawQuery": True, "rawSql": sql, "format": result_format}


def panel(path: Path, pack_filters=()) -> dict:
    """The Grafana panel of one panel file."""
    sql = path.read_text(encoding="utf-8-sig").strip()     # -sig: editors on Windows may add a BOM
    settings = {**DEFAULTS, "title": _title(path)}
    if sql.startswith("--"):
        first_line, _, sql = sql.partition("\n")
        parts = first_line[2:].split("|")
        if not all(":" in part for part in parts):
            raise ValueError(f"{path}: the first line must be settings, like '-- title: My panel | w: 24'")
        given = {name.strip(): value.strip() for name, value in (part.split(":", 1) for part in parts)}
        if unknown := set(given) - set(settings):
            raise ValueError(f"{path}: unknown panel settings {sorted(unknown)}; known: {sorted(settings)}")
        settings.update(given)
    sql = re.sub(r"\$include\(([\w.]+)\)",
                 lambda match: (path.parent / match[1]).read_text(encoding="utf-8-sig").strip(), sql)
    panel_type = settings["type"]
    if panel_type not in panels.TYPES:
        raise ValueError(f"{path}: unknown panel type {panel_type!r}; known: {sorted(panels.TYPES)}")
    # Grafana's browser side takes / ... / on a line for a regular expression and escapes a variable
    # inside it (\2000), which only fails in the browser, not through the API.
    if any("$__interval_ms" in line.partition("/")[2].rpartition("/")[0] for line in sql.splitlines()):
        raise ValueError(f"{path}: $__interval_ms between two '/' on a line breaks in the browser; "
                         "use a / (b * c)")
    if "$filters" not in sql and "$site_filters" not in sql:
        raise ValueError(f"{path}: the query needs $filters or $site_filters, or it ignores the dashboard's "
                         "time range and filters")
    sql = sql.strip().replace("$filters", _where([*FILTERS, *pack_filters])) \
        .replace("$site_filters", _where([*list(FILTERS)[:2], *pack_filters]))
    grafana_panel = {"type": panel_type, "title": settings["title"], "datasource": DATASOURCE,
                     "gridPos": {"w": int(settings["w"]), "h": int(settings["h"])},
                     "targets": [_target(sql, "time_series" if panel_type == "timeseries" else "table")]}
    result_columns = panels.result_columns(sql)
    if panel_type in ("barchart", "stackedbars") and len(result_columns) < 2:
        raise ValueError(f"{path}: a {panel_type} panel needs its result columns named with AS, the x axis or "
                         f"label first; found {result_columns}")
    panels.TYPES[panel_type](grafana_panel, result_columns, settings["unit"])
    return grafana_panel


def _variables(table: str, multi: list[str], pack_filters: dict) -> list[dict]:
    """The dashboard's filters, which Grafana calls variables."""
    labels = {**FILTERS, **pack_filters}
    names = list(labels)
    # default: one value, because rates and latencies of different streams don't mix
    one_value = {"multi": False, "includeAll": False}
    several_values = {"multi": True, "includeAll": True, "current": {"text": ["All"], "value": ["$__all"]}}
    return [{"name": name, "label": labels[name], "type": "query", "datasource": DATASOURCE,
             # each filter lists the values left by the filters before it
             "query": {"query": f"SELECT DISTINCT {name} FROM {table} WHERE {_where(names[:position])} ORDER BY 1"},
             "refresh": 2,                          # on a time range change: lists what has data in the range
             # a pack's own filter narrows one stream, so it starts at All
             **(several_values if name in multi or name in pack_filters else one_value)}
            for position, name in enumerate(names)]


def dashboard(pack: Path) -> dict:
    """The Grafana dashboard of one query pack."""
    pack_settings = yaml.safe_load((pack / "dashboard.yaml").read_text(encoding="utf-8"))
    pack_filters = pack_settings.get("filters") or {}
    if repeated := set(pack_filters) & set(FILTERS):
        raise ValueError(f"{pack}: filters {sorted(repeated)} are on every dashboard already")
    placed, x, y, line_height = [], 0, 0, 0        # Grafana's grid is 24 wide; x, y: where the next panel goes

    def place(grafana_panel: dict) -> None:
        nonlocal x, y, line_height
        width, height = grafana_panel["gridPos"]["w"], grafana_panel["gridPos"]["h"]
        if x + width > 24:                           # doesn't fit: next line
            x, y, line_height = 0, y + line_height, 0
        grafana_panel["gridPos"].update(x=x, y=y)
        grafana_panel["id"] = len(placed) + 1
        placed.append(grafana_panel)
        x, line_height = x + width, max(line_height, height)

    for section in sorted(folder for folder in pack.iterdir() if folder.is_dir()):
        x = 24                                       # a section starts on a new line
        place({"type": "row", "title": _title(section), "collapsed": False, "gridPos": {"w": 24, "h": 1}})
        for panel_file in sorted(section.glob("[!_]*.sql")):
            place(panel(panel_file, pack_filters))
    multi = pack_settings.get("multi") or []
    if unknown := set(multi) - set(FILTERS):
        raise ValueError(f"{pack}: unknown filters in multi {sorted(unknown)}; known: {list(FILTERS)}")
    title = pack_settings["title"]
    uid = "v2x-" + re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if len(uid) > 40:
        raise ValueError(f"{pack}: title {title!r} is too long for a Grafana uid (36 characters)")
    return {"uid": uid, "title": title,
            "tags": ["v2x"], "schemaVersion": 41, "time": {"from": "now-2d", "to": "now"}, "refresh": "5m",
            "templating": {"list": _variables(pack_settings["table"], multi, pack_filters)}, "panels": placed}


def build_all(root: Path = ROOT) -> dict[str, dict]:
    """Every pack below root, by dashboard uid."""
    dashboards = {}
    for pack_file in sorted(root.rglob("dashboard.yaml")):
        built = dashboard(pack_file.parent)
        if built["uid"] in dashboards:
            raise ValueError(f"{pack_file}: a dashboard titled {built['title']!r} already exists")
        dashboards[built["uid"]] = built
    return dashboards

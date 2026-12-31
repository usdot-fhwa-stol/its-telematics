"""Panel types of the query packs: what each one expects from its query and how it is drawn.

  timeseries   first column `time`, the others are lines; a text column gives one line per value.
               Columns, or values written as '...' AS, named nominal* / target* / limit* /
               trend* are grey dashed reference lines
  stats        rows of `stat`, `value`, with `ord` giving their order: a small table of numbers,
               or with unit none of values written as text
  barchart     first column is the x axis, the others are bars (e.g. a histogram)
  stackedbars  one horizontal 100 % bar per row: first column is its label, the others are ordered
               classes with one fixed colour each; `other` / `unavailable` are grey, and classes
               that are 0 in every row are hidden
  table        the query result as it is; the unit is for its numbers, not for the tag columns
"""

from __future__ import annotations

import re

GREY, DARK_GREY = "#8a8a85", "#5b5b57"
BAR_COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]
# stacked-bar classes: neighbours stay distinguishable, also with colour-vision deficiency
CLASS_COLORS = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#0ca30c", "#9085e9"]
REFERENCE = ("nominal", "target", "limit", "trend")
LEGEND = {"showLegend": True, "displayMode": "list", "placement": "bottom"}
TAG_COLUMNS = ("source", "msg_type", "site", "sender_id")     # the tags of every metric row


def result_columns(sql: str) -> list[str]:
    """Result column names: the aliases of the first top-level SELECT (outside WITH blocks and
    brackets, so CAST(x AS INTERVAL) isn't read as one). Double-quoted aliases are allowed."""
    body = re.sub(r"--[^\n]*", "", sql)
    depth = start = 0
    for token in re.finditer(r"\(|\)|\bSELECT\b", body, re.I):
        depth += {"(": 1, ")": -1}.get(token[0], 0)
        if token[0].upper() == "SELECT" and depth == 0:
            start = token.end()
            break
    select = re.split(r"\bFROM\b", body[start:], maxsplit=1, flags=re.I)[0]
    outside_brackets, depth = [], 0
    for char in select:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0 and char not in "()":
            outside_brackets.append(char)
    return [quoted or plain
            for quoted, plain in re.findall(r'\bAS\s+(?:"([^"]+)"|(\w+))', "".join(outside_brackets), re.I)]


def _by_name(name: str, **properties) -> dict:
    """A Grafana override for the column `name`; custom__lineWidth stands for custom.lineWidth."""
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": key.replace("__", "."), "value": value} for key, value in properties.items()]}


def _color(color: str) -> dict:
    return {"mode": "fixed", "fixedColor": color}


def _label(name: str) -> str:
    return name.replace("_", " ")


def timeseries(panel: dict, columns: list[str], unit: str) -> None:
    panel["fieldConfig"] = {
        "defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 0, "showPoints": "never",
                                              "spanNulls": False}},       # a gap in the data stays a gap
        "overrides": [_by_name(series, displayName=_label(series), color=_color(GREY), custom__lineWidth=1,
                               custom__lineStyle={"fill": "dash", "dash": [8, 6]})
                      for series in columns + re.findall(r"'(\w+)' AS", panel["targets"][0]["rawSql"])
                      if series.split("_")[0] in REFERENCE]}
    panel["options"] = {"legend": LEGEND, "tooltip": {"mode": "multi"}}


def stats(panel: dict, columns: list[str], unit: str) -> None:
    panel["type"] = "table"
    panel["transformations"] = [{"id": "organize", "options": {"excludeByName": {"ord": True}}}]
    # unit none: the values are text; with decimals, Grafana showed the count 3101997 as "3101997.0"
    decimals = {} if unit == "none" else {"decimals": 1}
    panel["fieldConfig"] = {"defaults": {"custom": {"align": "auto"}}, "overrides": [
        _by_name("stat", displayName="Statistic", custom__width=160),
        _by_name("value", displayName="Value", unit=unit, **decimals, custom__align="right")]}
    panel["options"] = {"showHeader": True, "cellHeight": "md", "footer": {"show": False}}


def barchart(panel: dict, columns: list[str], unit: str) -> None:
    x, bars = columns[0], columns[1:]
    panel["fieldConfig"] = {"defaults": {"unit": "none"}, "overrides": [
        _by_name(x, displayName=_label(x), custom__axisLabel=_label(x)),
        *[_by_name(bar, unit=unit, displayName=_label(bar), color=_color(BAR_COLORS[position % len(BAR_COLORS)]),
                   custom__fillOpacity=80)
          for position, bar in enumerate(bars)]]}
    panel["options"] = {"xField": x, "showValue": "never", "barWidth": 0.97, "groupWidth": 0.9, "stacking": "none",
                    "xTickLabelSpacing": 60, "tooltip": {"mode": "multi"},
                    "legend": {**LEGEND, "showLegend": len(bars) > 1}}


def stackedbars(panel: dict, columns: list[str], unit: str) -> None:
    panel["type"] = "barchart"
    classes = [column for column in columns[1:] if column not in ("other", "unavailable")]
    hidden = {"legend": True, "tooltip": True, "viz": True}
    panel["fieldConfig"] = {
        "defaults": {"unit": unit, "min": 0, "max": 100, "decimals": 0, "custom": {"fillOpacity": 85, "lineWidth": 0}},
        "overrides": [_by_name(column, color=_color(CLASS_COLORS[classes.index(column) % len(CLASS_COLORS)]
                                                    if column in classes else DARK_GREY)) for column in columns[1:]]
        + [{"matcher": {"id": "byValue", "options": {"reducer": "max", "op": "lte", "value": 0}},
            "properties": [{"id": "custom.hideFrom", "value": hidden}]}]}
    panel["options"] = {"xField": columns[0], "orientation": "horizontal", "stacking": "normal", "showValue": "auto",
                    "barWidth": 0.6, "groupWidth": 0.7, "tooltip": {"mode": "multi"}, "legend": LEGEND}


def table(panel: dict, columns: list[str], unit: str) -> None:
    # a tag is text: with the unit, Grafana showed sender id 42062 as "11.7 hours"
    panel["fieldConfig"] = {"defaults": {"unit": unit},
                            "overrides": [_by_name(tag, unit="string") for tag in TAG_COLUMNS]}


TYPES = {draw.__name__: draw for draw in (timeseries, stats, barchart, stackedbars, table)}

"""Settings shared by all v2x_analytics services, read from the environment (see sample.env)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

RAW_TABLE = "v2x_message"         # raw messages from every source, written by the ingestors

_DURATION = re.compile(r"^(\d+)([hdw])$")
_HOURS = {"h": 1, "d": 24, "w": 168}


def duration_hours(value: str) -> int:
    """InfluxDB retention string ('72h', '3d', '1w') -> hours."""
    match = _DURATION.match(value.strip())
    if not match:
        raise ValueError(f"retention must look like 72h, 3d or 1w, got {value!r}")
    return int(match[1]) * _HOURS[match[2]]


def influx_token() -> str:
    """V2X_INFLUX_TOKEN, or the token in V2X_INFLUX_TOKEN_FILE: the influxdb3 admin token file,
    either JSON ({"token": "..."}) or the bare token."""
    if token := os.environ.get("V2X_INFLUX_TOKEN"):
        return token
    path = os.environ.get("V2X_INFLUX_TOKEN_FILE")
    if not path:
        return ""
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    try:
        return json.loads(text)["token"]
    except (ValueError, KeyError, TypeError):
        return text


def j2735_spec_path() -> str:
    """The compiled J2735 spec file (see codec/spec.py)."""
    return os.environ.get("V2X_J2735_SPEC") or "/j2735/J2735_2024.pkl"


def j2735_spec_sha256() -> str:
    """Expected SHA-256 of the spec file; empty = not checked."""
    return os.environ.get("V2X_J2735_SPEC_SHA256", "").strip().lower()


def _list(name: str, default: str) -> list[str]:
    """Comma list, upper-cased; repeats dropped (a repeated type would run twice on one progress file)."""
    return list(dict.fromkeys(v.strip().upper() for v in os.environ.get(name, default).split(",") if v.strip()))


@dataclass
class Settings:
    influx_url: str = field(default_factory=lambda: os.environ.get("V2X_INFLUX_URL", "http://localhost:8181"))
    influx_token: str = field(default_factory=influx_token)
    raw_db: str = field(default_factory=lambda: os.environ.get("V2X_RAW_DB", "raw_v2x_message"))
    raw_retention: str = field(default_factory=lambda: os.environ.get("V2X_RAW_RETENTION", "3d"))
    msg_types: list[str] = field(default_factory=lambda: _list("V2X_INGEST_MSG_TYPES", "SPAT,MAP,SDSM"))
    poll_interval_s: float = field(default_factory=lambda: float(os.environ.get("V2X_INGEST_POLL_INTERVAL", "120")))
    workers: int = field(default_factory=lambda: int(os.environ.get("V2X_INGEST_WORKERS", "8")))
    state_dir: str = field(default_factory=lambda: os.environ.get("V2X_STATE_DIR", "/state"))
    s3_bucket: str = field(default_factory=lambda: os.environ.get("V2X_S3_BUCKET", ""))
    s3_archive: str = field(default_factory=lambda: os.environ.get("V2X_S3_ARCHIVE", ""))
    s3_layout: str = field(default_factory=lambda: os.environ.get("V2X_S3_LAYOUT", "ode").strip().lower())
    metrics_db: str = field(default_factory=lambda: os.environ.get("V2X_METRICS_DB", "v2x_metrics"))
    metrics_retention: str = field(default_factory=lambda: os.environ.get("V2X_METRICS_RETENTION", "7d"))
    metrics_modules: list[str] = field(
        default_factory=lambda: [m.lower() for m in _list("V2X_METRICS_MODULES", "all")])
    metrics_poll_interval_s: float = field(
        default_factory=lambda: float(os.environ.get("V2X_METRICS_POLL_INTERVAL", "60")))
    metrics_workers: int = field(default_factory=lambda: int(os.environ.get("V2X_METRICS_WORKERS", "4")))
    sites_file: str = field(default_factory=lambda: os.environ.get("V2X_SITES_FILE", "/config/sites.yaml"))
    grafana_url: str = field(default_factory=lambda: os.environ.get("V2X_GRAFANA_URL", "http://127.0.0.1:3000"))
    grafana_user: str = field(default_factory=lambda: os.environ.get("V2X_GRAFANA_USER", ""))
    grafana_password: str = field(default_factory=lambda: os.environ.get("V2X_GRAFANA_PASSWORD", ""))

    def __post_init__(self):
        duration_hours(self.raw_retention)        # fail at startup, not on first use
        duration_hours(self.metrics_retention)

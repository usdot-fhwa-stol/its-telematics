"""Publishes the dashboards to Grafana through its HTTP API: the InfluxDB datasource, a
"V2X Analytics" folder and one dashboard per query pack.

The API, not provisioning files, because Grafana also runs in deployments without V2X analytics:
this way its image and service stay as they are, and the InfluxDB token is stored encrypted by
Grafana instead of in a file it reads. Publishing again overwrites changes made in Grafana; to
keep a changed dashboard, save it as a copy.
"""

from __future__ import annotations

import logging
import time

import requests

from .builder import DATASOURCE

log = logging.getLogger(__name__)

FOLDER = {"uid": "v2x-analytics", "title": "V2X Analytics"}


class Grafana:
    """Grafana's HTTP API, signed in as the given user."""

    def __init__(self, url: str, user: str, password: str, session: requests.Session | None = None):
        self.url = url.rstrip("/")
        self.session = session or requests.Session()
        self.session.auth = (user, password)
        self.session.headers["X-Grafana-Org-Id"] = "1"       # the default organisation, whatever the user's current one

    def wait_ready(self, timeout_s: float = 300, every_s: float = 2) -> None:
        """Wait for Grafana (it may start after this service, and migrates its database first)."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                if self.session.get(f"{self.url}/api/health", timeout=5).status_code == 200:
                    return
            except (requests.Timeout, requests.ConnectionError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Grafana not ready at {self.url}")
            time.sleep(every_s)

    def call(self, method: str, path: str, accepted: tuple = (), **request_args) -> requests.Response:
        """Send one request; an error status that is not in `accepted` raises."""
        response = self.session.request(method, self.url + path, timeout=30, **request_args)
        if response.status_code >= 300 and response.status_code not in accepted:
            raise RuntimeError(f"Grafana {method} {path} failed {response.status_code}: {response.text[:300]}")
        return response


def publish(grafana: Grafana, dashboards: dict[str, dict], influx_url: str, influx_token: str, db: str) -> None:
    """Create or update the datasource, the folder and the dashboards; remove dashboards of removed packs."""
    datasource = {**DATASOURCE, "name": "V2X metrics", "access": "proxy", "url": influx_url,
                  # timeInterval: below 1 s Grafana's $__dateBin would get a bin of 0 seconds
                  "jsonData": {"version": "SQL", "dbName": db, "httpMode": "POST", "timeInterval": "1s",
                               "insecureGrpc": not influx_url.startswith("https")},
                  "secureJsonData": {"token": influx_token}}
    updated = grafana.call("PUT", f"/api/datasources/uid/{datasource['uid']}", accepted=(404,), json=datasource)
    if updated.status_code == 404:                                             # not there yet
        grafana.call("POST", "/api/datasources", json=datasource)
    grafana.call("POST", "/api/folders", accepted=(409, 412), json=FOLDER)     # already there
    for dashboard in dashboards.values():
        grafana.call("POST", "/api/dashboards/db",
                     json={"dashboard": dashboard, "folderUid": FOLDER["uid"], "overwrite": True})
    in_folder = grafana.call("GET", "/api/search", params={"folderUIDs": FOLDER["uid"], "type": "dash-db"}).json()
    for existing in in_folder:
        # a removed pack's dashboard; users' copies in the folder have other uids and stay
        if existing["uid"].startswith("v2x-") and existing["uid"] not in dashboards:
            grafana.call("DELETE", f"/api/dashboards/uid/{existing['uid']}")
    log.info("published to Grafana folder %r: %s", FOLDER["title"], ", ".join(dashboards))

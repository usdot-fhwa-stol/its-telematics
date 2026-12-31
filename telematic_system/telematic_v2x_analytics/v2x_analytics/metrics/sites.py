"""Sites: which location a message belongs to.

The registry file (V2X_SITES_FILE) names the ids that senders use, see config/sites.example.yaml.
A sender that isn't listed gets the site `unassigned:<sender id>`, so it can still be filtered
and shows up as something to name.
"""

from __future__ import annotations

import logging
import os

import yaml

log = logging.getLogger(__name__)


def sender_id(msg_type: str, msg: dict) -> str | None:
    """The id a message says it comes from: SDSM sourceID, SPaT / MAP intersection id (the first
    one), BSM / PSM temporary id."""
    try:
        if msg_type == "SDSM":
            return str(msg["sourceID"])
        if msg_type in ("SPAT", "MAP"):
            return str(msg["intersections"][0]["id"]["id"])
        if msg_type == "BSM":
            return str(msg["coreData"]["id"])
        if msg_type == "PSM":
            return str(msg["id"])
    except (KeyError, IndexError, TypeError):
        pass
    return None


class Sites:
    """The site registry: gives the site name of a sender id."""

    def __init__(self, path: str = ""):
        entries = []
        if path and os.path.isfile(path):
            entries = yaml.safe_load(open(path, encoding="utf-8")) or []
        else:
            log.warning("no site registry at %r: every sender is unassigned", path)
        self.site_of_id = {str(sender).lower(): entry["site"] for entry in entries for sender in entry.get("ids", [])}

    def site(self, sender: str | None) -> str:
        return self.site_of_id.get(sender) or (f"unassigned:{sender}" if sender else "unassigned")

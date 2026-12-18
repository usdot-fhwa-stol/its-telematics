"""ODE layout: the Kafka topic backups the ODE's S3 sink writes, one stream per message type.

Compact files in UTC hour folders, one JSON per line:
  s3://<bucket>/<archive>/compact/topic.<Topic>/year=YYYY/month=MM/day=DD/hour=HH/
      topic.<Topic>+<partition>+<start offset>.json.gz
  line: {"asn1": "<MessageFrame hex>", "odeReceivedAt": "<ISO UTC>", "originIp": "..."}

Rows get the tags archive, topic and partition, and the fields origin_ip and offset.
offset = file start offset + line number, the Kafka record's own identity.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Iterable

from ..s3 import Record, S3Layout

TOPICS = {"SPAT": "OdeSpatJson", "MAP": "OdeMapJson", "TIM": "OdeTimJson", "BSM": "OdeBsmJson",
          "PSM": "OdePsmJson", "SDSM": "OdeSdsmJson"}
FILE_RE = re.compile(r"topic\.\w+\+(?P<partition>\d+)\+(?P<offset>\d+)\.json\.gz$")


def topics_for(msg_types: list[str]) -> dict[str, str]:
    """J2735 message types -> ODE topic names."""
    unknown = [msg_type for msg_type in msg_types if msg_type not in TOPICS]
    if unknown:
        raise ValueError(f"no ODE topic for message types {unknown}; supported: {sorted(TOPICS)}")
    return {msg_type: TOPICS[msg_type] for msg_type in msg_types}


def to_ms(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class OdeLayout(S3Layout):
    source = "ode"
    # The sink can write a file after its hour folder has passed, even after later files of
    # the same partition.
    relist_hours = 2

    def __init__(self, archive: str, msg_type: str):
        if not archive:
            raise ValueError("V2X_S3_ARCHIVE must be set")
        self.archive, self.msg_type = archive, msg_type
        self.name, self.topic = msg_type, topics_for([msg_type])[msg_type]
        self.progress_file = f"ode_s3_{archive.replace('/', '_')}_{self.topic}.json"   # archive may be a path

    def keys(self, s3, bucket: str, hour: dt.datetime) -> list[str]:
        prefix = (f"{self.archive}/compact/topic.{self.topic}/"
                  f"year={hour:%Y}/month={hour:%m}/day={hour:%d}/hour={hour:%H}/")
        pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        return [obj["Key"] for page in pages for obj in page.get("Contents", []) if FILE_RE.search(obj["Key"])]

    def file_tags(self, key: str) -> dict:
        return {"archive": self.archive, "topic": self.topic, "partition": FILE_RE.search(key)["partition"]}

    def records(self, key: str, lines: list[str]) -> Iterable[Record | None]:
        start_offset = int(FILE_RE.search(key)["offset"])
        for line_number, line in enumerate(lines):
            try:
                record = json.loads(line)
                received_ms, payload = to_ms(record["odeReceivedAt"]), record["asn1"]
            except (ValueError, KeyError, TypeError):
                yield None
                continue
            offset = start_offset + line_number
            yield Record(received_ms, offset, self.msg_type, payload,
                         {"origin_ip": record.get("originIp"), "offset": offset})


def layouts(settings) -> list[OdeLayout]:
    """One stream per message type in V2X_INGEST_MSG_TYPES."""
    topics_for(settings.msg_types)                 # unknown types fail here, with the supported list
    return [OdeLayout(settings.s3_archive, msg_type) for msg_type in settings.msg_types]

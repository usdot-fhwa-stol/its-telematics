"""latency: how late does each message arrive?

Table latency, one row per message, at the message's own generation time:
  tags    source, msg_type, site, sender_id, msg_key (SDSM only)
  fields  latency_e2e_ms    receive time - generation time
          latency_delta_ms  |latency - latency of the stream's previous message|, for jitter
Generation time: SDSM sDSMTimeStamp; SPaT intersection moy + timeStamp; BSM coreData.secMark and
PSM secMark (ms in the minute; the minute comes from the receive time, so their latency must be
under 30 s). Percentiles, histograms and clock drift are computed from these rows in the queries.
"""

from __future__ import annotations

from collections import defaultdict

from ...framework import Message, MetricModule
from ...timestamps import sdsm_time_ms, time_from_ms_in_minute

MAX_JITTER_GAP_MS = 1000     # no jitter across a longer silence: it would compare unrelated messages


def generation_ms(message: Message) -> int | None:
    """The message's own timestamp as UTC epoch ms; None if it has no usable one."""
    received_ms, body = message.received_ms, message.msg
    try:
        if message.msg_type == "SDSM":
            return sdsm_time_ms(body, received_ms)
        if message.msg_type == "SPAT":
            # the first intersection only: it is the one the framework takes the sender and site from
            intersection = body["intersections"][0]
            minute_of_year = intersection.get("moy", body.get("timeStamp"))
            return time_from_ms_in_minute(received_ms, intersection.get("timeStamp"), minute_of_year)
        core = body["coreData"] if message.msg_type == "BSM" else body
        return time_from_ms_in_minute(received_ms, core.get("secMark"))
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


class LatencyModule(MetricModule):
    name = "latency"
    msg_types = {"SDSM", "SPAT", "BSM", "PSM"}

    def process(self, window_ms, msgs):
        streams = defaultdict(list)
        for message in msgs:
            if (generated_ms := generation_ms(message)) is not None:
                streams[message.source, message.msg_type, message.site, message.sender_id].append(
                    (generated_ms, message))
        for stream in streams.values():
            # (generation time, latency); not kept between windows, which are recomputed in any order
            previous = None
            for generated_ms, message in sorted(stream, key=lambda item: item[0]):
                latency_ms = float(message.received_ms - generated_ms)
                fields = {"latency_e2e_ms": latency_ms}
                if previous and 0 < generated_ms - previous[0] <= MAX_JITTER_GAP_MS:
                    fields["latency_delta_ms"] = abs(latency_ms - previous[1])
                previous = (generated_ms, latency_ms)
                tags = message.tags()
                if message.msg_type == "SDSM":
                    # one sensor frame split over several SDSMs has one timestamp: msgCnt keeps them apart
                    tags["msg_key"] = message.msg.get("msgCnt")
                self.write("latency", tags, fields, generated_ms)

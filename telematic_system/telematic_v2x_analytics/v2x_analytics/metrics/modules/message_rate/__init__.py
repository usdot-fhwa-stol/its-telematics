"""message_rate: is each sender's stream arriving, and at what rate?

Table message_rate (tags source, msg_type, site, sender_id): messages received per second and
their size, fields `messages` and `bytes`, at the receive time. A second without messages has no
row, so silences (gaps), rates over longer periods, throughput and delivery ratios are all
computed from this table in the queries; that keeps the module without state, and late data
simply completes the counts.
"""

from collections import Counter

from ...framework import MetricModule


class MessageRateModule(MetricModule):
    name = "message_rate"
    msg_types = None

    def process(self, window_ms, msgs):
        counts, sizes, tags = Counter(), Counter(), {}
        for m in msgs:
            stream = (m.source, m.msg_type, m.site, m.sender_id)
            tags[stream] = m.tags()
            counts[stream, m.received_ms // 1000] += 1
            sizes[stream, m.received_ms // 1000] += m.size
        for (stream, second), n in counts.items():
            self.write("message_rate", tags[stream], {"messages": n, "bytes": sizes[stream, second]}, second * 1000)

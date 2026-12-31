"""example: messages per minute, per source, message type and site.

A template for a new metric. To add one:
  1. Copy this folder to modules/<your_metric>/ and rename the class, `name` and the table.
  2. Set `msg_types` to the J2735 types you need (None = all) and compute your rows in process().
  3. Add a test like test/test_metrics.py::test_example_counts_messages_per_minute.
  4. Nothing to register: V2X_METRICS_MODULES=all runs every folder (or list the ones wanted).
  5. Put its panels, one SQL file each, in dashboard/ (see dashboards/builder.py).
The framework does the rest: reading, decoding, sites, late data, restarts and writing.
"""

from collections import Counter

from ...framework import MetricModule


class ExampleModule(MetricModule):
    name = "example"
    msg_types = None

    def process(self, window_ms, msgs):
        counts = Counter((m.source, m.msg_type, m.site, m.received_ms // 60_000) for m in msgs)
        for (source, msg_type, site, minute), n in counts.items():
            # time comes from the messages, so processing the window again overwrites these rows
            self.write("example", {"source": source, "msg_type": msg_type, "site": site}, {"messages": n},
                       minute * 60_000)

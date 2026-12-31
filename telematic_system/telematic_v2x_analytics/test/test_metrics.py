import re
import threading

import pytest

from v2x_analytics.codec import J2735Codec
from v2x_analytics.codec.spec import build
from v2x_analytics.common.influx import InfluxAuthError
from v2x_analytics.metrics import modules
from v2x_analytics.metrics.__main__ import run
from v2x_analytics.metrics.framework import (FULL_SCAN_MS, PARALLEL_MIN_PAYLOADS, RECENT_MS, WINDOW_MS, Decoder,
                                             Message, MetricModule, MetricsRunner)
from v2x_analytics.metrics.modules.example import ExampleModule
from v2x_analytics.metrics.modules.message_rate import MessageRateModule
from v2x_analytics.metrics.sites import Sites, sender_id

from .test_codec import FAKE_ASN, FAKE_MESSAGE, frame_hex

W0 = 1_800_000_000_000 // WINDOW_MS * WINDOW_MS      # the start of the first window, ms
NOW = W0 + 3 * WINDOW_MS
SPAT = {"messageId": 19, "value": ["SPAT", {"intersections": [{"id": {"id": 1000}}]}]}
SDSM = {"messageId": 41, "value": ["SensorDataSharingMessage", {"sourceID": "0a0b0c0d"}]}


class FakeWriter:
    """Stands in for the InfluxDB writer: keeps the rows the modules and the framework write."""

    def __init__(self):
        self.rows, self.rejected_batches = [], 0

    def write(self, row):
        self.rows.append(row)

    def flush(self):
        pass

    def table(self, name):
        """The table's rows, with the time in ms as the modules give it."""
        return sorted(((row.time // 1_000_000, row.tags, row.fields) for row in self.rows if row.table == name),
                      key=lambda row: (row[0], str(row[1])))


class FakeInflux:
    """Answers the framework's three queries from `raw` rows (ms, source, msg_type, payload)."""

    def __init__(self, raw):
        self.raw, self.out = list(raw), FakeWriter()

    def writer(self, db):
        return self.out

    def query(self, db, sql):
        start_ms, end_ms = (int(ns) // 1_000_000 for ns in re.findall(r"to_timestamp_nanos\((\d+)\)", sql))
        if "metrics_progress" in sql:
            return [{"window_ns": window_ms * 1_000_000, **fields}
                    for window_ms, _, fields in self.out.table("metrics_progress") if start_ms <= window_ms < end_ms]
        rows = sorted(row for row in self.raw if start_ms <= row[0] < end_ms)
        if only := re.search(r"msg_type IN \((.*?)\)", sql):
            rows = [row for row in rows if f"'{row[2]}'" in only[1]]
        if "count(*)" in sql:
            windows = [ms // WINDOW_MS * WINDOW_MS for ms, *_ in rows]
            return [{"window_ns": window_ms * 1_000_000, "n_rows": windows.count(window_ms)}
                    for window_ms in set(windows)]
        return [{"time_ns": ms * 1_000_000 + 7, "source": source, "msg_type": msg_type, "payload": payload}
                for ms, source, msg_type, payload in rows]


class FakeDecoder:
    """Stands in for the J2735 decoder: `frames` gives the decoded frame of each payload name."""

    def __init__(self, frames):
        self.frames, self.decoded = frames, []

    def decode(self, payloads):
        self.decoded += payloads
        return [self.frames.get(p) for p in payloads]

    def close(self):
        pass


def make_runner(influx, frames=None, mods=(ExampleModule,), sites=None):
    decoder = FakeDecoder(frames or {"spat": SPAT, "sdsm": SDSM})
    return MetricsRunner(influx, "raw", "metrics", list(mods), sites or Sites(), decoder, retention_hours=72)


def msg(ms, msg_type="SPAT", site="A", sender="1000"):
    return Message("ode", msg_type, site, sender, ms, {}, size=100)


def test_example_counts_messages_per_minute():
    writer = FakeWriter()
    ExampleModule(writer).process(W0, [msg(W0), msg(W0 + 59_999), msg(W0 + 60_000), msg(W0, "MAP")])
    assert writer.table("example") == [
        (W0, {"source": "ode", "msg_type": "MAP", "site": "A"}, {"messages": 1}),
        (W0, {"source": "ode", "msg_type": "SPAT", "site": "A"}, {"messages": 2}),
        (W0 + 60_000, {"source": "ode", "msg_type": "SPAT", "site": "A"}, {"messages": 1})]


def test_message_rate_counts_per_sender_per_second():
    writer = FakeWriter()
    MessageRateModule(writer).process(W0, [msg(W0), msg(W0 + 999), msg(W0 + 1000), msg(W0, sender="2000")])
    tags = {"source": "ode", "msg_type": "SPAT", "site": "A", "sender_id": "1000"}
    assert writer.table("message_rate") == [(W0, tags, {"messages": 2, "bytes": 200}),
                                       (W0, {**tags, "sender_id": "2000"}, {"messages": 1, "bytes": 100}),
                                       (W0 + 1000, tags, {"messages": 1, "bytes": 100})]


def test_each_window_is_processed_once():
    influx = FakeInflux([(W0 + 5, "ode", "SPAT", "spat"), (W0 + WINDOW_MS + 5, "ode", "SDSM", "sdsm")])
    runner = make_runner(influx)
    assert runner.cycle(NOW) == {"windows": 2, "messages": 2, "undecodable": 0, "duplicates": 0}
    assert [(tags["msg_type"], tags["site"]) for _, tags, _ in influx.out.table("example")] == [
        ("SPAT", "unassigned:1000"), ("SDSM", "unassigned:0a0b0c0d")]
    assert runner.cycle(NOW)["windows"] == 0


def test_window_with_new_rows_is_processed_again():
    influx = FakeInflux([(W0 + 5, "ode", "SPAT", "spat"), (W0 + WINDOW_MS + 5, "ode", "SPAT", "spat")])
    runner = make_runner(influx)
    runner.cycle(NOW)
    influx.raw.append((W0 + 9, "ode", "SPAT", "spat"))              # a late file fills in the first window
    assert runner.cycle(NOW) == {"windows": 1, "messages": 2, "undecodable": 0, "duplicates": 0}
    assert influx.out.table("example")[-2][2] == {"messages": 2}    # rewritten at the same time: overwrites


def test_old_windows_are_checked_on_the_full_scans_only():
    influx = FakeInflux([(W0, "ode", "SPAT", "spat")])
    runner = make_runner(influx)
    runner.cycle(NOW)
    influx.raw.append((NOW - RECENT_MS - WINDOW_MS, "ode", "SPAT", "spat"))      # e.g. a backfill
    assert runner.cycle(NOW + 60_000)["windows"] == 0
    assert runner.cycle(NOW + FULL_SCAN_MS)["windows"] == 1


def test_recent_scan_starts_at_a_window_start():
    now = W0 + RECENT_MS + 100_000                                   # the 3 hours end inside the first window
    runner = make_runner(FakeInflux([(W0 + 5, "ode", "SPAT", "spat"), (W0 + 200_000, "ode", "SPAT", "spat")]))
    assert runner.cycle(now)["windows"] == 1
    assert runner.cycle(now + 1)["windows"] == 0


def test_window_is_not_marked_done_when_its_rows_are_rejected():
    influx = FakeInflux([(W0 + 5, "ode", "SPAT", "spat")])
    runner = make_runner(influx)
    influx.out.flush = lambda: setattr(influx.out, "rejected_batches", 1)
    with pytest.raises(RuntimeError, match="rejected"):
        runner.cycle(NOW)
    assert not influx.out.table("metrics_progress")
    assert W0 not in runner.processed_rows


def test_restart_continues_from_saved_progress():
    influx = FakeInflux([(W0 + 5, "ode", "SPAT", "spat")])
    make_runner(influx).cycle(NOW)
    assert make_runner(influx).cycle(NOW)["windows"] == 0
    influx.raw.append((W0 + WINDOW_MS, "ode", "SPAT", "spat"))
    assert make_runner(influx).cycle(NOW)["windows"] == 1
    # a metric enabled later gets the windows that were done without it
    assert make_runner(influx, mods=[ExampleModule, MessageRateModule]).cycle(NOW)["windows"] == 2


def test_repeats_decode_once_and_bad_or_duplicate_rows_are_skipped():
    raw = [(W0 + 1, "ode", "SPAT", "spat"), (W0 + 1, "ode", "SPAT", "spat"),      # delivered twice
           (W0 + 2, "ode", "SPAT", "spat"), (W0 + 3, "ode", "SPAT", "junk"),
           (W0 + 4, "ode", "SPAT", "unknown")]
    runner = make_runner(FakeInflux(raw), {"spat": SPAT, "unknown": {"messageId": 999, "value": "00ff"}})
    assert runner.cycle(NOW) == {"windows": 1, "messages": 2, "undecodable": 2, "duplicates": 1}
    assert sorted(runner.decoder.decoded) == ["junk", "spat", "unknown"]


def test_module_gets_only_its_message_types():
    got = []

    class OnlySdsm(MetricModule):
        name, msg_types = "only_sdsm", {"SDSM"}

        def process(self, window_ms, msgs):
            got.extend(m.msg_type for m in msgs)

    make_runner(FakeInflux([(W0, "ode", "SPAT", "spat"), (W0 + 1, "ode", "SDSM", "sdsm")]), mods=[OnlySdsm]).cycle(NOW)
    assert got == ["SDSM"]
    assert modules.get(["only_sdsm"]) == [OnlySdsm]
    del MetricModule.registry["only_sdsm"]


def test_only_the_message_types_the_modules_use_are_read_and_decoded():
    class OnlySdsm(MetricModule):
        name, msg_types = "only_sdsm", {"SDSM"}

        def process(self, window_ms, msgs):
            pass

    influx = FakeInflux([(W0, "ode", "SPAT", "spat"), (W0 + 1, "ode", "SDSM", "sdsm")])
    runner = make_runner(influx, mods=[OnlySdsm])
    assert runner.cycle(NOW)["messages"] == 1
    assert runner.decoder.decoded == ["sdsm"]
    influx.raw.append((W0 + 2, "ode", "SPAT", "spat"))              # a type no module uses: nothing to compute
    assert runner.cycle(NOW)["windows"] == 0
    assert make_runner(influx, mods=[OnlySdsm, ExampleModule]).msg_types is None      # example uses every type
    del MetricModule.registry["only_sdsm"]


class FakeRunner:
    """Stands in for the MetricsRunner in the service loop: each pass raises or returns the next outcome."""

    def __init__(self, stop, *outcomes):
        self.stop, self.outcomes, self.passes = stop, list(outcomes), 0

    def cycle(self):
        self.passes += 1
        outcome = self.outcomes.pop(0)
        if not self.outcomes:
            self.stop.set()                                         # the last one: end the loop after it
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_failed_pass_is_retried_and_reported_with_once():
    stop = threading.Event()
    runner = FakeRunner(stop, RuntimeError("InfluxDB down"), {"windows": 1})
    assert run(runner, 0, False, stop) is False
    assert runner.passes == 2      # logged, then the next pass
    assert run(FakeRunner(threading.Event(), RuntimeError("InfluxDB down")), 0, True, threading.Event()) is True


def test_auth_error_stops_the_service():
    runner = FakeRunner(threading.Event(), InfluxAuthError("401"), {"windows": 0})
    assert run(runner, 0, False, threading.Event()) is True
    assert runner.passes == 1    # no retry


def test_unknown_module_name_lists_the_available_ones():
    with pytest.raises(ValueError, match="example.*message_rate"):
        modules.get(["example", "nope"])
    assert {ExampleModule, MessageRateModule} <= set(modules.get(["all"]))


def test_sites_from_registry_and_fallback(tmp_path):
    f = tmp_path / "sites.yaml"
    f.write_text('- site: Main St & 1st St\n  ids: ["0A0B0C0D", 1000]\n')
    sites = Sites(str(f))
    assert sites.site(sender_id("SDSM", SDSM["value"][1])) == sites.site(sender_id("SPAT", SPAT["value"][1])) \
        == "Main St & 1st St"
    assert sites.site("77") == "unassigned:77"
    assert sites.site(None) == "unassigned"
    assert sender_id("BSM", {"coreData": {"id": "aa"}}) == "aa"
    assert sender_id("PSM", {"id": "bb"}) == "bb"
    assert sender_id("MAP", {}) is None
    assert sender_id("TIM", {}) is None


def test_decoder_workers_give_the_same_result_in_order(tmp_path, monkeypatch):
    build(FAKE_ASN.parent, tmp_path / "fake.pkl", "test")
    monkeypatch.setenv("V2X_J2735_SPEC", str(tmp_path / "fake.pkl"))
    codec = J2735Codec()
    payloads = [frame_hex(codec.spec, {**FAKE_MESSAGE, "count": i % 100}) for i in range(PARALLEL_MIN_PAYLOADS)]
    payloads.append("zz")
    decoder = Decoder(2)
    frames = decoder.decode(payloads)
    decoder.close()
    assert [f["value"][1]["count"] for f in frames[:-1]] == [i % 100 for i in range(PARALLEL_MIN_PAYLOADS)]
    assert frames[-1] is None
    assert Decoder(1).decode(payloads[:3] + ["zz"])[-1] is None

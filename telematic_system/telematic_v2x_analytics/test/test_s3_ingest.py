import datetime as dt
import gzip
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from v2x_analytics.common.influx import InfluxAuthError
from v2x_analytics.ingest.__main__ import run
from v2x_analytics.ingest.layouts.ode import OdeLayout, topics_for
from v2x_analytics.ingest.s3 import FairSlots, ReadProgress, S3Ingestor

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 8, 12, 30, tzinfo=UTC)
ARCHIVE = "arch"
SAMPLE = Path(__file__).parent / "data" / "ode" / "topic.OdeSpatJson+0+100.json.gz"


class FakeS3:
    """In-memory bucket: key -> list of JSON lines, with the paginator API the ingestor uses."""

    def __init__(self):
        self.objects = {}

    def put(self, topic, hour, partition, offset, records):
        key = (f"{ARCHIVE}/compact/topic.{topic}/year={hour:%Y}/month={hour:%m}/day={hour:%d}/hour={hour:%H}/"
               f"topic.{topic}+{partition}+{offset}.json.gz")
        self.objects[key] = gzip.compress("\n".join(json.dumps(r) for r in records).encode())

    def get_paginator(self, _):
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in objects if k.startswith(Prefix)]}
        return Paginator()

    def get_object(self, Bucket, Key):
        class Body:
            def read(_):
                return self.objects[Key]
        return {"Body": Body()}


class FakeWriter:
    """Keeps the written lines, parsed back (test values have no spaces or commas)."""

    def __init__(self):
        self.rows, self.send_s = [], 0.0

    def write_line(self, line):
        head, fields, t = line.split(" ")
        table, *tags = head.split(",")
        self.rows.append({"table": table, "tags": dict(kv.split("=", 1) for kv in tags),
                          "fields": {k: v.strip('"') for k, v in (kv.split("=", 1) for kv in fields.split(","))},
                          "time": int(t)})

    def flush(self):
        pass


def rec(t: dt.datetime, payload="0013ab"):
    return {"asn1": payload, "odeReceivedAt": t.isoformat().replace("+00:00", "Z"), "originIp": "10.0.0.1"}


def ns(t: dt.datetime, offset=0):
    return int(t.timestamp() * 1000) * 1_000_000 + offset


def progress_file(tmp_path, msg_type):
    return tmp_path / OdeLayout(ARCHIVE, msg_type).progress_file


def make(tmp_path, s3, msg_type="SPAT", retention_hours=72, stop=None):
    return S3Ingestor(s3, ThreadPoolExecutor(2), FakeWriter(), "bucket", OdeLayout(ARCHIVE, msg_type),
                      retention_hours, ReadProgress(progress_file(tmp_path, msg_type)), FairSlots(4), stop)


def test_topics_for_maps_types_and_rejects_unknown():
    assert topics_for(["SPAT", "SDSM"]) == {"SPAT": "OdeSpatJson", "SDSM": "OdeSdsmJson"}
    with pytest.raises(ValueError):
        topics_for(["NOPE"])


def test_requires_bucket_and_archive(tmp_path):
    with pytest.raises(ValueError):
        S3Ingestor(FakeS3(), None, FakeWriter(), "", OdeLayout(ARCHIVE, "SPAT"), 72,
                   ReadProgress(tmp_path / "s.json"), FairSlots(1))
    with pytest.raises(ValueError):
        OdeLayout("", "SPAT")


def test_sample_ode_file_is_read_through_the_layout(tmp_path):
    # test/data/ode holds a file as the ODE's S3 sink writes it (made-up messages)
    s3 = FakeS3()
    hour = dt.datetime(2026, 12, 8, 12, tzinfo=UTC)
    s3.objects[f"{ARCHIVE}/compact/topic.OdeSpatJson/year=2026/month=12/day=08/hour=12/{SAMPLE.name}"] = \
        SAMPLE.read_bytes()
    ing = make(tmp_path, s3)
    assert ing.poll(NOW) == {"messages": 3, "bad_lines": 1, "files": 1}
    assert [r["fields"]["offset"] for r in ing.writer.rows] == ["100i", "101i", "103i"]   # line 3 has no asn1
    assert ing.writer.rows[0]["time"] == ns(hour + dt.timedelta(seconds=1), 100)
    assert ing.writer.rows[0]["tags"]["partition"] == "0"


def test_rows_have_shared_tags_and_offset_in_time(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 100, [rec(h), rec(h)])           # same ms: must not overwrite
    ing = make(tmp_path, s3)
    stats = ing.poll(NOW)
    rows = ing.writer.rows
    assert stats["messages"] == 2
    assert [r["time"] for r in rows] == [ns(h, 100), ns(h, 101)]
    assert [r["fields"]["offset"] for r in rows] == ["100i", "101i"]
    assert rows[0]["table"] == "v2x_message"
    assert rows[0]["tags"] == {"archive": ARCHIVE, "msg_type": "SPAT", "partition": "0", "source": "ode",
                               "topic": "OdeSpatJson"}
    assert rows[0]["fields"]["payload"] == "0013ab" and rows[0]["fields"]["origin_ip"] == "10.0.0.1"
    assert rows[0]["fields"]["ingested_ms"].endswith("i")


def test_fresh_start_reads_back_to_retention_only(tmp_path):
    s3 = FakeS3()
    old, recent = NOW - dt.timedelta(hours=80), NOW - dt.timedelta(hours=70)
    s3.put("OdeSpatJson", old.replace(minute=0), 0, 0, [rec(old)])
    s3.put("OdeSpatJson", recent.replace(minute=0), 0, 1, [rec(recent)])
    ing = make(tmp_path, s3, retention_hours=72)
    stats = ing.poll(NOW)
    assert stats["messages"] == 1
    assert ing.writer.rows[0]["time"] == ns(recent, 1)


def test_restart_reads_only_new_files(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [rec(h), rec(h)])
    make(tmp_path, s3).poll(NOW)

    s3.put("OdeSpatJson", h, 0, 2, [rec(h)])                     # arrives after the first poll
    ing = make(tmp_path, s3)                                     # new process, same progress file
    stats = ing.poll(NOW + dt.timedelta(minutes=2))
    assert stats["messages"] == 1
    assert [r["fields"]["offset"] for r in ing.writer.rows] == ["2i"]


def test_state_is_saved_after_each_hour(tmp_path):
    s3 = FakeS3()
    h0, h1 = NOW.replace(minute=0) - dt.timedelta(hours=3), NOW.replace(minute=0) - dt.timedelta(hours=2)
    s3.put("OdeSpatJson", h0, 0, 0, [rec(h0)])
    s3.put("OdeSpatJson", h1, 0, 1, [rec(h1)])
    ing = make(tmp_path, s3)

    def fail_on_second_hour(key):
        if "hour=" + f"{h1:%H}" in key:
            raise RuntimeError("stopped mid-backfill")
        return S3Ingestor._fetch(ing, key)
    ing._fetch = fail_on_second_hour
    with pytest.raises(RuntimeError):
        ing.poll(NOW)

    saved = ReadProgress(progress_file(tmp_path, "SPAT")).data
    assert saved["hour"] == h0.isoformat()
    assert [key.rsplit("/", 1)[-1] for key in saved["read"][h0.isoformat()]] == ["topic.OdeSpatJson+0+0.json.gz"]


def test_late_file_two_hours_back_is_still_read(tmp_path):
    s3 = FakeS3()
    h2 = NOW.replace(minute=0) - dt.timedelta(hours=2)
    s3.put("OdeSpatJson", h2, 0, 50, [rec(h2)])
    make(tmp_path, s3).poll(NOW)

    s3.put("OdeSpatJson", h2, 0, 10, [rec(h2 + dt.timedelta(minutes=59))])  # written late, lower offset
    ing = make(tmp_path, s3)
    assert ing.poll(NOW)["messages"] == 1


def test_corrupt_state_starts_from_retention(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [rec(h)])
    progress_file(tmp_path, "SPAT").write_text("")          # e.g. cut short by a power loss
    assert make(tmp_path, s3).poll(NOW)["messages"] == 1


def test_stop_ends_the_poll_without_marking_the_hour(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [rec(h)])
    stop = threading.Event()
    stop.set()
    ing = make(tmp_path, s3, stop=stop)
    assert ing.poll(NOW) == {} and ing.progress.data["hour"] is None


def test_bad_lines_are_counted_not_written(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [{"no": "asn1"}, {"asn1": None, "odeReceivedAt": "2026-12-08T12:00:00Z"}, rec(h)])
    ing = make(tmp_path, s3)
    stats = ing.poll(NOW)
    assert stats["bad_lines"] == 2 and stats["messages"] == 1


def test_unreadable_object_is_skipped_and_marked_read(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [rec(h)])
    s3.put("OdeSpatJson", h, 0, 1, [rec(h)])
    s3.objects[next(k for k in s3.objects if "+0+1." in k)] = b"not gzip"
    ing = make(tmp_path, s3)
    assert ing.poll(NOW)["messages"] == 1                        # the good file is still read
    assert len(ing.progress.data["read"][h.isoformat()]) == 2       # not retried every poll


def test_progress_file_name_with_a_path_archive():
    assert "/" not in OdeLayout("prod/ode", "SPAT").progress_file


def test_each_type_has_its_own_state(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSpatJson", h, 0, 0, [rec(h)])
    s3.put("OdeSdsmJson", h, 0, 0, [rec(h), rec(h)])
    spat, sdsm = make(tmp_path, s3, "SPAT"), make(tmp_path, s3, "SDSM")
    assert spat.poll(NOW)["messages"] == 1 and sdsm.poll(NOW)["messages"] == 2
    assert {r["tags"]["msg_type"] for r in sdsm.writer.rows} == {"SDSM"}
    assert progress_file(tmp_path, "SPAT").exists() and progress_file(tmp_path, "SDSM").exists()


def test_failing_type_does_not_stop_the_others(tmp_path):
    s3 = FakeS3()
    h = NOW.replace(minute=0)
    s3.put("OdeSdsmJson", h, 0, 0, [rec(h)])
    spat, sdsm = make(tmp_path, s3, "SPAT"), make(tmp_path, s3, "SDSM")

    def broken(now=None):
        raise RuntimeError("S3 down")
    spat.poll = broken
    stop, failed = threading.Event(), threading.Event()
    run(spat, 0, True, stop, failed)                             # logs the error, doesn't raise
    sdsm.poll = lambda now=None, _p=sdsm.poll: _p(NOW)
    run(sdsm, 0, True, stop, failed)
    assert len(sdsm.writer.rows) == 1 and not stop.is_set()
    assert failed.is_set()                                       # --once still reports the failure


def test_auth_error_stops_all_types(tmp_path):
    ing = make(tmp_path, FakeS3())

    def refused(now=None):
        raise InfluxAuthError("401")
    ing.poll = refused
    stop, failed = threading.Event(), threading.Event()
    run(ing, 0, False, stop, failed)                             # returns instead of retrying forever
    assert stop.is_set() and failed.is_set()


def test_fair_slots_hand_a_released_slot_to_the_longest_waiter():
    # threading.Semaphore lets the releasing thread take the slot straight back, so a type with
    # hundreds of queued backfill downloads starved another type's live files.
    slots = FairSlots(1)
    slots.__enter__()                                            # backfill holds the only slot
    got = []
    live = threading.Thread(target=lambda: (slots.__enter__(), got.append("live"), slots.__exit__()))
    live.start()
    while not slots.waiters:
        time.sleep(0.001)
    slots.__exit__()                                             # backfill releases ...
    taken_back = threading.Event()
    again = threading.Thread(target=lambda: (slots.__enter__(), taken_back.set(), slots.__exit__()))
    again.start()                                                # ... and asks again at once
    live.join(5)
    again.join(5)
    assert got == ["live"] and taken_back.is_set()


def test_fair_slots_cap_concurrent_holders():
    slots, lock, active, peak = FairSlots(3), threading.Lock(), [0], [0]

    def work():
        with slots:
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.005)
            with lock:
                active[0] -= 1
    threads = [threading.Thread(target=work) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert peak[0] == 3

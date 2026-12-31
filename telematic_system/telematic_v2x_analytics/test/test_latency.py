import datetime as dt

from v2x_analytics.metrics.framework import Message
from v2x_analytics.metrics.modules.latency import LatencyModule
from v2x_analytics.metrics.timestamps import time_from_ms_in_minute

from .test_metrics import FakeWriter

UTC = dt.timezone.utc
T0 = int(dt.datetime(2026, 12, 2, 16, 13, tzinfo=UTC).timestamp() * 1000)       # a minute start, ms
MOY = (T0 - int(dt.datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)) // 60_000


def message(msg_type, received_ms, body, sender="s1"):
    return Message("ode", msg_type, "A", sender, received_ms, body)


def sdsm(received_ms, ms_in_minute, msg_cnt=1, offsets=()):
    stamp = {"year": 2026, "month": 12, "day": 2, "hour": 16, "minute": 13, "second": ms_in_minute, "offset": 0}
    return message("SDSM", received_ms, {"msgCnt": msg_cnt, "sDSMTimeStamp": stamp,
                                         "objects": [{"detObjCommon": {"measurementTime": o}} for o in offsets]})


def spat(received_ms, ms_in_minute, moy=MOY):
    return message("SPAT", received_ms, {"intersections": [{"id": {"id": 1}, "moy": moy, "timeStamp": ms_in_minute},
                                                           {"id": {"id": 2}, "moy": moy, "timeStamp": 0}]})


def bsm(received_ms, sec_mark):
    return message("BSM", received_ms, {"coreData": {"id": "aa", "secMark": sec_mark}})


def rows(msgs):
    writer = FakeWriter()
    LatencyModule(writer).process(0, msgs)
    return writer.table("latency")


def test_latency_per_message_type_at_the_generation_time():
    tags = {"source": "ode", "site": "A", "sender_id": "s1"}
    got = rows([sdsm(T0 + 1300, 1000, msg_cnt=7, offsets=(100, 50)), spat(T0 + 2600, 2000),
                bsm(T0 + 3040, 3000), message("PSM", T0 + 4050, {"secMark": 4000})])
    assert got == [
        (T0 + 1000, {**tags, "msg_type": "SDSM", "msg_key": 7},
         {"latency_e2e_ms": 300.0}),
        (T0 + 2000, {**tags, "msg_type": "SPAT"}, {"latency_e2e_ms": 600.0}),      # the first intersection
        (T0 + 3000, {**tags, "msg_type": "BSM"}, {"latency_e2e_ms": 40.0}),
        (T0 + 4000, {**tags, "msg_type": "PSM"}, {"latency_e2e_ms": 50.0})]


def test_ms_in_minute_takes_the_minute_closest_to_the_receive_time():
    assert time_from_ms_in_minute(T0 + 100, 59_900) == T0 - 100                  # sent just before the minute
    assert time_from_ms_in_minute(T0 + 59_950, 20) == T0 + 60_020                # sender clock ahead, next minute
    assert time_from_ms_in_minute(T0 + 59_000, 58_900, MOY + 1) == T0 + 58_900   # moy rolled before timeStamp
    assert time_from_ms_in_minute(T0 + 500, 60_999) == T0 + 999                  # leap second value, minute before
    assert [fields for _, _, fields in rows([bsm(T0 + 100, 59_900), spat(T0 + 59_000, 58_900, MOY + 1)])] == [
        {"latency_e2e_ms": 200.0}, {"latency_e2e_ms": 100.0}]


def test_jitter_is_within_a_stream_and_not_across_a_silence():
    got = rows([bsm(T0 + 150, 100), bsm(T0 + 280, 200), bsm(T0 + 1260, 1200),    # latency 50, 80, 60
                bsm(T0 + 2290, 2201),                                            # 1001 ms after the last one
                message("PSM", T0 + 400, {"secMark": 300})])                     # another stream
    assert [fields.get("latency_delta_ms") for _, _, fields in got] == [None, 30.0, None, 20.0, None]


def test_same_timestamp_sdsms_are_all_kept():
    got = rows([sdsm(T0 + 300, 100, msg_cnt=1), sdsm(T0 + 310, 100, msg_cnt=2)])
    assert [(t, tags["msg_key"]) for t, tags, _ in got] == [(T0 + 100, 1), (T0 + 100, 2)]
    assert all("latency_delta_ms" not in fields for _, _, fields in got)


def test_message_without_a_usable_timestamp_is_skipped():
    assert rows([message("SDSM", T0, {"msgCnt": 1}), message("SPAT", T0, {"intersections": []}),
                 message("SPAT", T0, {"intersections": [{"id": {"id": 1}}]}), message("BSM", T0, {}),
                 bsm(T0, 65_535), message("PSM", T0, {"msgCnt": 1}),
                 sdsm(T0, 65_535), sdsm(T0 + 2 * 86_400_000, 0)]) == []        # unavailable; a day off


def test_same_messages_give_the_same_rows():
    msgs = [sdsm(T0 + 300, 100, offsets=(100,)), sdsm(T0 + 420, 200, msg_cnt=2), spat(T0 + 700, 100), bsm(T0 + 50, 0)]
    first, again = rows(msgs), rows(msgs)
    assert first == again
    assert len(first) == 4

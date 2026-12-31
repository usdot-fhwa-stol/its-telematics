"""The messages' own timestamps as UTC epoch ms, for the metric modules that need them."""

from __future__ import annotations

import calendar
import datetime as dt
from functools import lru_cache

UTC = dt.timezone.utc
# A timestamp further than this from the receive time is a broken clock or field, not a latency;
# as a row time it could even be outside what InfluxDB accepts.
MAX_OFF_MS = 86_400_000


@lru_cache(maxsize=64)
def _minute_ms(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return calendar.timegm(dt.datetime(year, month, day, hour, minute).timetuple()) * 1000


def sdsm_time_ms(sdsm: dict, recv_ms: int) -> int | None:
    """sDSMTimeStamp (`second` is the ms within the minute, `offset` minutes from UTC); None when
    a part is missing or "unavailable" (e.g. month 0, second 65535) or the result is implausible."""
    stamp = sdsm.get("sDSMTimeStamp") or {}
    try:
        if not 0 <= stamp["second"] <= 60999:
            return None
        minute_start = _minute_ms(stamp["year"], stamp["month"], stamp["day"], stamp["hour"], stamp["minute"])
        time_ms = minute_start + stamp["second"] - stamp.get("offset", 0) * 60_000
    except (KeyError, TypeError, ValueError):
        return None
    return time_ms if abs(time_ms - recv_ms) <= MAX_OFF_MS else None


def time_from_ms_in_minute(recv_ms: int, ms_in_minute, minute_of_year=None) -> int | None:
    """Full time from a J2735 DSecond (ms in the minute, 0..60999), optionally with MinuteOfYear.

    Starts from minute_of_year (SPaT moy) or, without it, the minute of the receive time (BSM /
    PSM secMark, so their latency must be under 30 s), then takes the candidate closest to the
    receive time: a minute earlier or later (also fixes controllers that roll moy about 1.6 s
    before timeStamp wraps), and for moy the year before or after (a message sent just before
    New Year and received just after it)."""
    if not isinstance(ms_in_minute, int) or not 0 <= ms_in_minute <= 60999:
        return None
    received = dt.datetime.fromtimestamp(recv_ms / 1000, UTC)
    if isinstance(minute_of_year, int) and 0 <= minute_of_year < 527040:
        minute_starts = [_minute_ms(year, 1, 1, 0, 0) + minute_of_year * 60_000
                         for year in (received.year - 1, received.year, received.year + 1)]
    else:
        minute_starts = [_minute_ms(received.year, received.month, received.day, received.hour, received.minute)]
    candidates = [start + ms_in_minute + shift for start in minute_starts for shift in (-60_000, 0, 60_000)]
    return min(candidates, key=lambda time_ms: abs(recv_ms - time_ms))

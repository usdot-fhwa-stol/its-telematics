"""The clock drift fit on simulated latency with a known drift. DataFusion is the SQL engine inside InfluxDB 3."""
import re
from pathlib import Path

import pytest

import v2x_analytics

np = pytest.importorskip("numpy")
pa = pytest.importorskip("pyarrow")
datafusion = pytest.importorskip("datafusion")

SECTION = Path(v2x_analytics.__file__).parent / "metrics/modules/latency/dashboard/20_clock_drift"
SQL = re.sub(r"\$include\(([\w.]+)\)", lambda match: (SECTION / match[1]).read_text(encoding="utf-8").strip(),
             (SECTION / "20_clock_stats.sql").read_text(encoding="utf-8")).replace("$filters", "true")
START_S = 1_798_718_400


def clock_stats(*senders, hours=6.0, on=lambda h: h >= 0):
    """The Clock stats values; a sender is its latency floor in ms as a function of the hour."""
    random = np.random.default_rng(1)
    s = np.arange(0, hours * 3600, 5.0)
    s = s[on(s / 3600)]
    latency = [floor(s / 3600) + random.exponential(15, len(s)) for floor in senders]
    n = len(s) * len(senders)
    table = pa.table({"time": pa.array(((START_S + np.tile(s, len(senders))) * 1e9).astype("int64"), pa.timestamp("ns")),
                      "latency_e2e_ms": np.concatenate(latency), "source": ["ode"] * n, "msg_type": ["SDSM"] * n,
                      "sender_id": np.repeat([str(i) for i in range(len(senders))], len(s)).tolist()})
    context = datafusion.SessionContext()
    context.from_arrow(table, name="latency")
    result = context.sql(SQL).to_pydict()
    return dict(zip(result["stat"], result["value"]))


def drift(*senders, **data):
    return float(clock_stats(*senders, **data)["Drift"].removesuffix(" ms/h"))


@pytest.mark.parametrize("rate", [0, 15.7, -41.3])
def test_drift_without_corrections(rate):
    assert drift(lambda h: 20 + rate * h) == pytest.approx(rate, abs=1)


@pytest.mark.parametrize("phase", [0, 0.25, 0.5, 0.75, 1, 1.25])
@pytest.mark.parametrize("rate, step, every_h", [(-41.3, 100, 3), (-40, 60, 1.5), (-133, 200, 1.5)])
def test_drift_does_not_depend_on_when_the_clock_is_corrected(rate, step, every_h, phase):
    floor = lambda h: 20 + rate * h + step * np.floor((h + phase) / every_h)
    assert drift(floor) == pytest.approx(rate, rel=0.05)
    assert drift(floor, hours=30, on=lambda h: h % 24 < 6) == pytest.approx(rate, rel=0.05)     # two 6-hour days


def test_a_clock_set_overnight_does_not_change_the_drift():
    floor = lambda h: 20 + 15.7 * h + 30 * (h > 12)
    assert drift(floor, hours=30, on=lambda h: h % 24 < 6) == pytest.approx(15.7, abs=0.5)


def test_no_values_for_several_senders():
    assert set(clock_stats(lambda h: 20 + 15.7 * h, lambda h: 150 - 41.3 * h).values()) == {"n/a"}


def test_no_drift_for_two_short_bursts():
    stats = clock_stats(lambda h: np.where(h < 1, 24.0, 17.0), hours=2.6, on=lambda h: (h < 1 / 12) | (h >= 2.5) & (h < 2.5 + 1 / 12))
    assert (stats["Drift"], stats["Drift rate"]) == ("n/a", "n/a")

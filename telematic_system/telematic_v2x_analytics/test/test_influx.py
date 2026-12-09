import pytest

from v2x_analytics.common.config import Settings, duration_hours, influx_token
from v2x_analytics.common.influx import InfluxClient, InfluxAuthError, Row, to_line


TIME_NS = 1_765_465_200_000_000_000


class Resp:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls, self.headers = list(responses), [], {}

    def _call(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)

    def put(self, url, **kw):
        return self._call("PUT", url, **kw)


def test_to_line_escapes_and_types():
    line = to_line(Row("t", {"site": "M St & 1st", "empty": ""}, {"n": 3, "x": 1.5, "s": 'a"b', "none": None}, 1000))
    assert line == r't,site=M\ St\ &\ 1st n=3i,x=1.5,s="a\"b" 1000'


def test_to_line_without_fields_is_skipped():
    assert to_line(Row("t", {"a": 1}, {"x": None}, 1)) is None


def test_ensure_database_creates_with_retention():
    session = FakeSession(Resp(200))
    InfluxClient("http://db:8181", "tok", session=session).ensure_database("raw_v2x_message", "3d")
    method, url, kw = session.calls[0]
    assert (method, url) == ("POST", "http://db:8181/api/v3/configure/database")
    assert kw["json"] == {"db": "raw_v2x_message", "retention_period": "3d"}
    assert session.headers["Authorization"] == "Bearer tok"


def test_ensure_database_updates_retention_if_it_exists():
    session = FakeSession(Resp(409), Resp(200))
    InfluxClient("http://db:8181", session=session).ensure_database("v2x_metrics", "7d")
    assert [c[0] for c in session.calls] == ["POST", "PUT"]


def test_ensure_database_raises_on_error():
    with pytest.raises(RuntimeError):
        InfluxClient("http://db:8181", session=FakeSession(Resp(401, "unauthorized"))).ensure_database("x", "3d")


def test_writer_drops_and_counts_a_rejected_batch():
    writer = InfluxClient("http://db:8181", session=FakeSession(Resp(400, "bad line"))).writer("raw")
    writer.write(Row("t", {}, {"x": 1}, TIME_NS))
    writer.flush()                                       # doesn't raise: retrying would stall the caller forever
    assert writer.rejected_batches == 1 and writer.written == 0


def test_writer_raises_on_auth_error():
    writer = InfluxClient("http://db:8181", session=FakeSession(Resp(401, "unauthorized"))).writer("raw")
    writer.write(Row("t", {}, {"x": 1}, TIME_NS))
    with pytest.raises(InfluxAuthError):
        writer.flush()


@pytest.mark.parametrize("status,text", [
    (500, "query error: error while planning query: Error during planning: table 'public.iox.t' not found"),  # 3.7
    (400, "Error during planning: table 'public.iox.t' not found"),                                             # 3.12
])
def test_query_of_a_table_not_written_yet_is_empty(status, text):
    assert InfluxClient("http://db:8181", session=FakeSession(Resp(status, text))).query("db", "SELECT x FROM t") == []


@pytest.mark.parametrize("value,hours", [("72h", 72), ("3d", 72), ("1w", 168)])
def test_duration_hours(value, hours):
    assert duration_hours(value) == hours


def test_duration_hours_rejects_other_formats():
    with pytest.raises(ValueError):
        duration_hours("3 days")


@pytest.mark.parametrize("content", ['{"token": "apiv3_abc", "name": "admin"}', "apiv3_abc\n"])
def test_influx_token_from_admin_token_file(tmp_path, monkeypatch, content):
    f = tmp_path / "admin.token"
    f.write_text(content)
    monkeypatch.delenv("V2X_INFLUX_TOKEN", raising=False)
    monkeypatch.setenv("V2X_INFLUX_TOKEN_FILE", str(f))
    assert influx_token() == "apiv3_abc"


def test_repeated_msg_types_run_once(monkeypatch):
    monkeypatch.setenv("V2X_INGEST_MSG_TYPES", "spat, MAP,SPAT")
    assert Settings().msg_types == ["SPAT", "MAP"]


def test_writer_counts_time_in_write_requests():
    writer = InfluxClient("http://db:8181", session=FakeSession(Resp(204))).writer("raw")
    writer.write(Row("t", {}, {"x": 1}, TIME_NS))
    writer.flush()
    assert writer.written == 1 and writer.send_s > 0


def test_writer_sends_nanoseconds_and_refuses_a_coarser_time():
    session = FakeSession(Resp(204))
    writer = InfluxClient("http://db:8181", session=session).writer("raw")
    with pytest.raises(ValueError):
        writer.write(Row("t", {}, {"x": 1}, TIME_NS // 1_000_000))       # milliseconds
    writer.write(Row("t", {}, {"x": 1}, TIME_NS))
    writer.flush()
    assert session.calls[0][2]["params"]["precision"] == "nanosecond"

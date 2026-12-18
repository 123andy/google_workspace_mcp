"""Gmail quota metering at the transport: the real discovery client over a fake socket.

Existing Gmail tests mock ``service`` (HttpMock), which bypasses
``_build_authorized_http``; these build the service the way production does and
script only the bytes that come back.
"""

import logging
from typing import Any, Optional

import google.auth.credentials
import httplib2
import pytest

import auth.google_auth as google_auth
import core.gmail_quota as gq
from auth.google_auth import build_google_service, recycling
from core.context import reset_current_tool_name, set_current_tool_name

USER = "Person@Example.com"


class FakeCredentials(google.auth.credentials.Credentials):
    """Always valid; refresh swaps the token, as a real refresh would."""

    def __init__(self) -> None:
        super().__init__()
        self.token = "token-0"
        self.refreshes = 0

    def refresh(self, request: Any) -> None:
        self.refreshes += 1
        self.token = f"token-{self.refreshes}"


class FakeHttp:
    """Stands in for httplib2.Http: records requests, replays scripted responses."""

    def __init__(self, responses: list[tuple[int, dict[str, str], str]]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, str, Any]] = []
        self.timeout = 60
        self.redirect_codes = set()

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: Optional[dict[str, str]] = None,
        redirections: int = 5,
        connection_type: Any = None,
    ) -> tuple[httplib2.Response, bytes]:
        self.requests.append((uri, method, body))
        status, extra_headers, content = self._responses.pop(0)
        response = httplib2.Response({"status": str(status), **extra_headers})
        return response, content.encode()

    def close(self) -> None:
        return None


def _json(status: int, content: str = "{}") -> tuple[int, dict[str, str], str]:
    return status, {"content-type": "application/json"}, content


def _error(code: int, reason: str) -> str:
    return (
        f'{{"error": {{"code": {code}, "message": "m", '
        f'"errors": [{{"reason": "{reason}"}}], "status": "RESOURCE_EXHAUSTED"}}}}'
    )


def _batch_response(
    parts: list[tuple[str, int, str]],
) -> tuple[int, dict[str, str], str]:
    """A multipart batch response; each part is (content-id suffix, status, body)."""
    chunks = []
    for content_id, status, body in parts:
        chunks.append(
            "--batch_xyz\r\nContent-Type: application/http\r\n"
            f"Content-ID: <response-batch + {content_id}>\r\n\r\n"
            f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\r\n"
            f"{body}\r\n"
        )
    chunks.append("--batch_xyz--\r\n")
    return (
        200,
        {"content-type": "multipart/mixed; boundary=batch_xyz"},
        "".join(chunks),
    )


@pytest.fixture
def meter_lines(caplog: pytest.LogCaptureFixture):
    gq.set_gmail_unit_counter(gq.GmailUnitCounter())
    with caplog.at_level(logging.INFO, logger="core.gmail_quota"):
        yield lambda prefix=gq.LOG_PREFIX: [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith(prefix + " ")
        ]
    gq.set_gmail_unit_counter(gq.GmailUnitCounter())


def _gmail(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[tuple[int, dict[str, str], str]],
    credentials: Optional[FakeCredentials] = None,
) -> tuple[Any, FakeHttp, FakeCredentials]:
    fake_http = FakeHttp(responses)
    monkeypatch.setattr(google_auth, "_acquire_http", lambda: fake_http)
    credentials = credentials or FakeCredentials()
    service = build_google_service("gmail", "v1", credentials, principal_email=USER)
    return service, fake_http, credentials


def _fields(line: str) -> dict[str, str]:
    return dict(item.split("=", 1) for item in line.split()[1:])


def test_single_request_logs_one_line_with_absent_format_priced_as_full(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, fake_http, _ = _gmail(monkeypatch, [_json(200, '{"id": "m1"}')])

    token = set_current_tool_name("get_gmail_message_content")
    try:
        service.users().messages().get(userId="me", id="secret-msg-id").execute()
    finally:
        reset_current_tool_name(token)

    [line] = meter_lines()
    assert _fields(line) == {
        "user": "person@example.com",
        "tool": "get_gmail_message_content",
        "method": "messages.get",
        "parts": "1",
        "units": "60",
        "status": "200",
        "reason": "-",
        "rejected_parts": "0",
        "minute_units": "60",
        "limit": "6000",
    }
    assert "secret-msg-id" not in line
    assert len(fake_http.requests) == 1


def test_query_text_and_ids_stay_out_of_the_line(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, _, _ = _gmail(monkeypatch, [_json(200, '{"messages": []}')])
    service.users().messages().list(userId="me", q="from:ceo merger").execute()

    [line] = meter_lines()
    assert "merger" not in line and "ceo" not in line
    assert _fields(line)["method"] == "messages.list"
    assert _fields(line)["units"] == "5"


def test_rejected_single_request_logs_status_and_reason(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, _, _ = _gmail(monkeypatch, [_json(429, _error(429, "rateLimitExceeded"))])

    with pytest.raises(Exception):
        service.users().messages().get(
            userId="me", id="m1", format="metadata"
        ).execute()

    [line] = meter_lines()
    fields = _fields(line)
    assert (fields["status"], fields["reason"], fields["rejected_parts"]) == (
        "429",
        "rateLimitExceeded",
        "1",
    )
    assert fields["units"] == "20"  # rejected requests still count


def test_credential_refresh_retry_is_metered_once(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, fake_http, credentials = _gmail(
        monkeypatch, [_json(401), _json(200, '{"id": "m1"}')]
    )

    service.users().messages().get(userId="me", id="m1").execute()

    assert credentials.refreshes == 1
    assert len(fake_http.requests) == 2
    [line] = meter_lines()
    assert _fields(line)["status"] == "200"
    assert _fields(line)["minute_units"] == "60"


def test_batch_prices_each_part_and_reports_rejected_parts(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, fake_http, _ = _gmail(monkeypatch, [])
    batch = service.new_batch_http_request()
    ids = ["a", "b", "c"]
    for message_id in ids:
        batch.add(
            service.users()
            .messages()
            .get(userId="me", id=message_id, format="metadata"),
            request_id=message_id,
        )
    fake_http._responses.append(
        _batch_response(
            [
                ("a", 200, '{"id": "a"}'),
                ("b", 429, _error(429, "rateLimitExceeded")),
                ("c", 403, _error(403, "userRateLimitExceeded")),
            ]
        )
    )
    batch.execute()

    [line] = meter_lines()
    fields = _fields(line)
    assert fields["method"] == "batch:messages.get"
    assert (fields["parts"], fields["units"], fields["status"]) == ("3", "60", "200")
    assert fields["rejected_parts"] == "2"
    assert fields["reason"] in ("rateLimitExceeded", "userRateLimitExceeded")
    [parts_line] = meter_lines(gq.PARTS_LOG_PREFIX)
    parts = _fields(parts_line)
    assert parts["statuses"] == "200:1,403:1,429:1"
    assert parts["reasons"] == "rateLimitExceeded:1,userRateLimitExceeded:1"
    assert len(fake_http.requests) == 1


def test_batch_401_redo_is_a_second_metered_request(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, fake_http, credentials = _gmail(monkeypatch, [])
    batch = service.new_batch_http_request()
    for message_id in ("a", "b"):
        batch.add(
            service.users().messages().get(userId="me", id=message_id),
            request_id=message_id,
        )
    fake_http._responses.extend(
        [
            _batch_response([("a", 200, '{"id": "a"}'), ("b", 401, "{}")]),
            _batch_response([("b", 200, '{"id": "b"}')]),
        ]
    )

    batch.execute()

    assert credentials.refreshes == 1
    lines = [_fields(line) for line in meter_lines()]
    assert [(f["parts"], f["units"], f["rejected_parts"]) for f in lines] == [
        ("2", "120", "1"),
        ("1", "60", "0"),
    ]
    assert lines[-1]["minute_units"] == "180"


def test_other_google_hosts_are_not_metered(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    fake_http = FakeHttp([_json(200, '{"files": []}')])
    monkeypatch.setattr(google_auth, "_acquire_http", lambda: fake_http)
    drive = build_google_service("drive", "v3", FakeCredentials(), principal_email=USER)
    drive.files().list().execute()

    assert len(fake_http.requests) == 1
    assert meter_lines() == []


def test_metering_off_sends_without_logging(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    monkeypatch.setenv(gq.METER_ENV, "false")
    service, fake_http, _ = _gmail(monkeypatch, [_json(200)])
    service.users().labels().list(userId="me").execute()

    assert len(fake_http.requests) == 1
    assert meter_lines() == []


def test_transport_error_is_logged_and_raised(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    service, fake_http, _ = _gmail(monkeypatch, [])

    def boom(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError("socket timed out")

    monkeypatch.setattr(fake_http, "request", boom)
    with pytest.raises(TimeoutError):
        service.users().labels().list(userId="me").execute()

    [line] = meter_lines()
    assert _fields(line)["status"] == "error"
    assert _fields(line)["reason"] == "TimeoutError"


def test_service_keeps_credentials_and_pools_only_the_raw_connection() -> None:
    """``manage_gmail_filter`` reads ``service._http.credentials``; the pool must
    hold the bare connection so no user's principal reaches the next user."""
    first_credentials = FakeCredentials()
    first = build_google_service(
        "gmail", "v1", first_credentials, principal_email="a@example.com"
    )
    assert first._http.credentials is first_credentials
    assert first._http.principal_email == "a@example.com"
    raw = first._http.http

    with recycling(first):
        pass

    assert type(raw) is httplib2.Http
    second = build_google_service(
        "gmail", "v1", FakeCredentials(), principal_email="b@example.com"
    )
    assert second._http.http is raw
    assert second._http.principal_email == "b@example.com"
    assert second._http is not first._http


class _LoopThread:
    def __init__(self) -> None:
        import asyncio
        import threading

        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join()
        self.loop.close()


def test_counter_round_trip_overlaps_the_gmail_request(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    """The counter only answers once the request is on the wire: if the meter
    waited for the counter before sending, this would time out (``-``)."""
    import asyncio
    import threading

    sent = threading.Event()

    class WaitsForSend:
        name = "fake"

        async def prepare(self) -> None:
            return None

        async def add(self, user: str, units: int) -> int:
            while not sent.is_set():
                await asyncio.sleep(0.005)
            return units

    runner = _LoopThread()
    try:
        gq.set_gmail_unit_counter(
            gq.GmailUnitCounter(WaitsForSend(), runner.loop, timeout=0.5)
        )
        service, fake_http, _ = _gmail(monkeypatch, [_json(200)])
        original = fake_http.request

        def request(*args: Any, **kwargs: Any) -> Any:
            sent.set()
            return original(*args, **kwargs)

        monkeypatch.setattr(fake_http, "request", request)
        service.users().labels().list(userId="me").execute()
    finally:
        runner.close()

    [line] = meter_lines()
    assert _fields(line)["minute_units"] == "1"


def test_slow_counter_logs_dash_and_does_not_hold_the_request(
    monkeypatch: pytest.MonkeyPatch, meter_lines
) -> None:
    import asyncio
    import time

    class Stuck:
        name = "fake"

        async def prepare(self) -> None:
            return None

        async def add(self, user: str, units: int) -> int:
            await asyncio.sleep(30)
            return units

    runner = _LoopThread()
    try:
        gq.set_gmail_unit_counter(
            gq.GmailUnitCounter(Stuck(), runner.loop, timeout=0.05)
        )
        service, _, _ = _gmail(monkeypatch, [_json(200)])
        started = time.monotonic()
        service.users().labels().list(userId="me").execute()
        assert time.monotonic() - started < 2
    finally:
        runner.close()

    [line] = meter_lines()
    assert _fields(line)["minute_units"] == "-"


def test_pricing_fault_fails_open(
    monkeypatch: pytest.MonkeyPatch, meter_lines, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("pricing bug")

    monkeypatch.setattr(gq, "price_request", broken)
    service, fake_http, _ = _gmail(monkeypatch, [_json(200, '{"labels": []}')])

    assert service.users().labels().list(userId="me").execute() == {"labels": []}
    assert len(fake_http.requests) == 1
    assert any(
        "metering failed while pricing" in r.getMessage() for r in caplog.records
    )


def test_response_parsing_fault_fails_open(
    monkeypatch: pytest.MonkeyPatch, meter_lines, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("parser bug")

    monkeypatch.setattr(gq, "error_reason", broken)
    service, _, _ = _gmail(monkeypatch, [_json(404, _error(404, "notFound"))])

    with pytest.raises(Exception) as excinfo:
        service.users().messages().get(userId="me", id="m1").execute()

    assert "404" in str(excinfo.value)  # googleapiclient's own HttpError, untouched
    assert any(
        "metering failed while reading the response" in r.getMessage()
        for r in caplog.records
    )


def test_malformed_error_bodies_do_not_raise() -> None:
    assert gq.error_reason(b'{"error":{"errors":5}}') is None
    assert gq.error_reason(b'{"error":{"errors":[5],"details":"x"}}') is None


def test_one_unreadable_batch_part_keeps_the_others() -> None:
    content = (
        "--b\r\nContent-Type: application/http\r\n\r\n"
        "HTTP/1.1 429 X\r\nContent-Type: application/json\r\n\r\n"
        f"{_error(429, 'rateLimitExceeded')}\r\n"
        "--b\r\nContent-Type: application/http\r\n\r\n"
        "garbage-without-a-status\r\n"
        "--b--\r\n"
    )
    outcomes = gq.parse_batch_response("multipart/mixed; boundary=b", content)
    assert outcomes == [
        gq.PartOutcome(429, "rateLimitExceeded"),
        gq.PartOutcome(0, None),
    ]

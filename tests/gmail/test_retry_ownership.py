"""One layer owns each retry: counted in HTTP requests on the real transport.

Rejected Gmail requests still spend the user's per-minute units, so a retry
ladder stacked on another multiplies the cost of the very condition it is
retrying. These tests build the service as production does and count what
reaches the socket.
"""

import asyncio
from typing import Any

import httplib2
import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError

import auth.google_auth as google_auth
from auth.google_auth import build_google_service
from core.gmail_quota import is_exhausted_quota_error, is_per_minute_rate_limit_error
from core.utils import handle_http_errors
from gmail.gmail_helpers import _is_retryable_error, send_message_once
from gmail.gmail_tools import (
    _fetch_message_with_retry,
    get_gmail_messages_content_batch,
    get_gmail_threads_content_batch,
)
from tests.auth.test_gmail_metering_transport import (
    FakeCredentials,
    FakeHttp,
    _batch_response,
    _error,
    _json,
)


def _unwrap(tool: Any) -> Any:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant)


def _gmail(monkeypatch: pytest.MonkeyPatch, responses: list) -> tuple[Any, FakeHttp]:
    fake_http = FakeHttp(responses)
    monkeypatch.setattr(google_auth, "_acquire_http", lambda: fake_http)
    service = build_google_service(
        "gmail", "v1", FakeCredentials(), principal_email="u@example.com"
    )
    return service, fake_http


def _http_error(status: int, reason: str) -> HttpError:
    return HttpError(
        httplib2.Response({"status": str(status)}), _error(status, reason).encode()
    )


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (429, "rateLimitExceeded", True),
        (403, "userRateLimitExceeded", True),
        (403, "rateLimitExceeded", True),
        (403, "dailyLimitExceeded", False),
        (403, "quotaExceeded", False),
        (429, "dailyLimitExceeded", False),
        (403, "storageQuotaExceeded", False),
        (403, "insufficientPermissions", False),
    ],
)
def test_only_per_minute_limits_are_retryable(
    status: int, reason: str, expected: bool
) -> None:
    error = _http_error(status, reason)
    assert is_per_minute_rate_limit_error(error) is expected
    assert _is_retryable_error(error) is expected


@pytest.mark.asyncio
async def test_batch_rate_limited_parts_are_refetched_once_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: 1 batch + 2 parts x 4 attempts = 9 requests. Now 1 + 2."""
    limited = _error(429, "rateLimitExceeded")
    service, fake_http = _gmail(
        monkeypatch,
        [
            _batch_response(
                [
                    ("m1", 200, '{"id": "m1", "payload": {"headers": []}}'),
                    ("m2", 429, limited),
                    ("m3", 429, limited),
                ]
            ),
            _json(429, limited),
            _json(429, limited),
        ],
    )

    result = await _unwrap(get_gmail_messages_content_batch)(
        service=service,
        message_ids=["m1", "m2", "m3"],
        user_google_email="u@example.com",
        format="metadata",
    )

    assert len(fake_http.requests) == 3
    assert "/batch" in fake_http.requests[0][0]
    assert "m2" in result and "m3" in result


@pytest.mark.asyncio
async def test_single_read_retries_per_minute_limits_in_one_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """googleapiclient adds no retries of its own under _fetch_with_retry."""
    limited = _error(429, "rateLimitExceeded")
    service, fake_http = _gmail(monkeypatch, [_json(429, limited)] * 4)

    _, message, error = await _fetch_message_with_retry(
        service, message_id="m1", message_format="metadata", log_prefix="test"
    )

    assert message is None and error is not None
    assert len(fake_http.requests) == 4


@pytest.mark.asyncio
async def test_daily_quota_errors_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fake_http = _gmail(
        monkeypatch, [_json(403, _error(403, "dailyLimitExceeded"))]
    )

    _, message, error = await _fetch_message_with_retry(
        service, message_id="m1", message_format="metadata", log_prefix="test"
    )

    assert message is None and isinstance(error, HttpError)
    assert len(fake_http.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_sends_are_never_retried(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    service, fake_http = _gmail(
        monkeypatch, [_json(status, _error(status, "rateLimitExceeded"))] * 4
    )

    with pytest.raises(Exception):
        await send_message_once(service, {"raw": "eA"})

    assert len(fake_http.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected", "absent"),
    [
        ("rateLimitExceeded", "Wait a minute", "do not retry"),
        ("dailyLimitExceeded", "do not retry", "Wait a minute"),
    ],
)
async def test_rate_limit_message_says_whether_to_retry(
    reason: str, expected: str, absent: str
) -> None:
    @handle_http_errors("probe_tool")
    async def probe() -> None:
        raise _http_error(403, reason)

    with pytest.raises(ToolError) as excinfo:
        await probe()

    message = str(excinfo.value)
    assert "re-authenticate" not in message
    assert expected in message
    assert absent not in message


TOP_LEVEL_REASON = '{"error": {"code": 403, "message": "m", "reason": "%s"}}'
STATUS_ONLY = '{"error": {"code": %d, "message": "m", "status": "RESOURCE_EXHAUSTED"}}'


def _raw_http_error(status: int, body: str) -> HttpError:
    return HttpError(httplib2.Response({"status": str(status)}), body.encode())


@pytest.mark.parametrize(
    ("status", "body", "per_minute", "exhausted"),
    [
        (403, TOP_LEVEL_REASON % "rateLimitExceeded", True, False),
        (403, TOP_LEVEL_REASON % "dailyLimitExceeded", False, True),
        (403, STATUS_ONLY % 403, True, False),
        (429, STATUS_ONLY % 429, True, False),
        (429, "", True, False),
    ],
    ids=[
        "top-level-rate",
        "top-level-daily",
        "status-only-403",
        "status-only-429",
        "empty-429",
    ],
)
def test_error_body_shapes_are_classified(
    status: int, body: str, per_minute: bool, exhausted: bool
) -> None:
    error = _raw_http_error(status, body)
    assert is_per_minute_rate_limit_error(error) is per_minute
    assert _is_retryable_error(error) is per_minute
    assert is_exhausted_quota_error(error) is exhausted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected", "absent"),
    [
        (TOP_LEVEL_REASON % "rateLimitExceeded", "Wait a minute", "do not retry"),
        (STATUS_ONLY % 403, "Wait a minute", "do not retry"),
        (TOP_LEVEL_REASON % "dailyLimitExceeded", "do not retry", "Wait a minute"),
    ],
    ids=["top-level-rate", "status-only", "top-level-daily"],
)
async def test_rate_limit_message_reads_every_body_shape(
    body: str, expected: str, absent: str
) -> None:
    @handle_http_errors("probe_tool")
    async def probe() -> None:
        raise _raw_http_error(403, body)

    with pytest.raises(ToolError) as excinfo:
        await probe()

    message = str(excinfo.value)
    assert expected in message
    assert absent not in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, _error(429, "rateLimitExceeded")),
        (403, TOP_LEVEL_REASON % "rateLimitExceeded"),
        (403, STATUS_ONLY % 403),
        (429, STATUS_ONLY % 429),
    ],
    ids=["reason-429", "top-level-403", "status-only-403", "status-only-429"],
)
async def test_rate_limited_batch_call_skips_the_sequential_fallback(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str
) -> None:
    """Before: 1 refused batch + 3 messages one by one. Now 1 request in all."""
    service, fake_http = _gmail(monkeypatch, [_json(status, body)])

    result = await _unwrap(get_gmail_messages_content_batch)(
        service=service,
        message_ids=["m1", "m2", "m3"],
        user_google_email="u@example.com",
        format="metadata",
    )

    assert len(fake_http.requests) == 1
    for message_id in ("m1", "m2", "m3"):
        assert f"Message {message_id}: <HttpError {status}" in result
    assert "Wait a minute" in result
    assert "do not retry" not in result


@pytest.mark.asyncio
async def test_rate_limited_threads_batch_skips_the_sequential_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fake_http = _gmail(monkeypatch, [_json(429, STATUS_ONLY % 429)])

    result = await _unwrap(get_gmail_threads_content_batch)(
        service=service,
        thread_ids=["t1", "t2"],
        user_google_email="u@example.com",
    )

    assert len(fake_http.requests) == 1
    assert "Thread t1: <HttpError 429" in result
    assert "Thread t2: <HttpError 429" in result
    assert "Wait a minute" in result


def test_rate_limit_check_tolerates_an_empty_error_body() -> None:
    from core.utils import _is_rate_limit_or_quota_error

    error = HttpError(httplib2.Response({"status": "403"}), b"")
    error.content = None
    assert _is_rate_limit_or_quota_error(error) is False


@pytest.mark.asyncio
async def test_batch_refused_for_daily_quota_skips_the_sequential_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every item would fail too, and each failure costs units: one request total."""
    service, fake_http = _gmail(
        monkeypatch, [_json(403, _error(403, "dailyLimitExceeded"))]
    )

    result = await _unwrap(get_gmail_messages_content_batch)(
        service=service,
        message_ids=["m1", "m2", "m3"],
        user_google_email="u@example.com",
        format="metadata",
    )

    assert len(fake_http.requests) == 1
    for message_id in ("m1", "m2", "m3"):
        assert f"Message {message_id}: <HttpError 403" in result
    assert result.count("dailyLimitExceeded") == 3
    assert "do not retry" in result
    assert "Wait a minute" not in result

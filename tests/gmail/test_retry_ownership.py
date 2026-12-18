"""One layer owns each retry: counted in HTTP requests on the real transport.

Rejected Gmail requests still spend the user's per-minute units, so a retry
ladder stacked on another multiplies the cost of the very condition it is
retrying. These tests build the service as production does and count what
reaches the socket.
"""

import asyncio
import json
from typing import Any

import httplib2
import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError

import auth.google_auth as google_auth
from auth.google_auth import build_google_service
from core.gmail_quota import (
    CONCURRENCY_LIMIT_HINT,
    EXHAUSTED_QUOTA_HINT,
    PER_MINUTE_LIMIT_HINT,
    is_concurrency_limit_error,
    is_exhausted_quota_error,
    is_per_minute_rate_limit_error,
    quota_error_hint,
)
from core.utils import handle_http_errors
from gmail.gmail_helpers import _is_retryable_error, send_message_once
from gmail.gmail_tools import (
    _fetch_message_with_retry,
    batch_modify_gmail_message_labels,
    get_gmail_messages_content_batch,
    get_gmail_threads_content_batch,
    search_gmail_messages,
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


IDS = ["i1", "i2", "i3", "i4", "i5"]
FAILED = ("i2", "i4")


async def _search(service: Any) -> str:
    return await _unwrap(search_gmail_messages)(
        service=service,
        query="q",
        user_google_email="u@example.com",
        include_headers=True,
    )


async def _content(service: Any) -> str:
    return await _unwrap(get_gmail_messages_content_batch)(
        service=service,
        message_ids=IDS,
        user_google_email="u@example.com",
        format="metadata",
    )


async def _threads(service: Any) -> str:
    return await _unwrap(get_gmail_threads_content_batch)(
        service=service, thread_ids=IDS, user_google_email="u@example.com"
    )


async def _label_verify(service: Any) -> str:
    return await _unwrap(batch_modify_gmail_message_labels)(
        service=service,
        user_google_email="u@example.com",
        message_ids=IDS,
        add_label_ids=["TRASH"],
        verify=True,
    )


_LISTED = json.dumps({"messages": [{"id": i, "threadId": i} for i in IDS]})
_METADATA = '{"id": "%s", "payload": {"headers": []}}'
_THREAD = '{"id": "%s", "messages": []}'
_LABELS = '{"id": "%s", "labelIds": ["TRASH"]}'

# (tool runner, requests made before the batch, a successful part body)
SITES = {
    "search-headers": (_search, [_json(200, _LISTED)], _METADATA),
    "content-batch": (_content, [], _METADATA),
    "threads-batch": (_threads, [], _THREAD),
    "label-verify": (_label_verify, [_json(200, "{}")], _LABELS),
}


def _parts(status: int, body: str, ok_body: str) -> list[tuple[str, int, str]]:
    return [(i, status, body) if i in FAILED else (i, 200, ok_body % i) for i in IDS]


def _google_error(code: int, message: str) -> str:
    """An error body shaped like Gmail's: message, reason and status."""
    return json.dumps(
        {
            "error": {
                "code": code,
                "message": message,
                "errors": [
                    {
                        "message": message,
                        "domain": "global",
                        "reason": "rateLimitExceeded",
                    }
                ],
                "status": "RESOURCE_EXHAUSTED",
            }
        }
    )


PER_MINUTE_429 = _google_error(
    429,
    "Quota exceeded for quota metric 'Total Query Cost' and limit 'Units per "
    "minute per user' of service 'gmail.googleapis.com' for consumer "
    "'project_number:1'.",
)
CONCURRENCY_429 = _google_error(429, "Too many concurrent requests for user.")


@pytest.mark.asyncio
@pytest.mark.parametrize("site", list(SITES))
@pytest.mark.parametrize(
    "limited",
    [PER_MINUTE_429, _error(429, "rateLimitExceeded")],
    ids=["units-per-minute", "reason-only"],
)
async def test_rate_limited_batch_parts_are_not_refetched(
    monkeypatch: pytest.MonkeyPatch, site: str, limited: str
) -> None:
    """The limit behaves like a rolling 60 s: a re-fetch a second later is refused too."""
    run, before, ok_body = SITES[site]
    service, fake_http = _gmail(
        monkeypatch, [*before, _batch_response(_parts(429, limited, ok_body))]
    )

    result = await run(service)

    assert len(fake_http.requests) - len(before) == 1
    assert "/batch" in fake_http.requests[-1][0]
    assert PER_MINUTE_LIMIT_HINT in result
    if site == "search-headers":
        assert result.count("Headers: not fetched (Gmail rate limit or quota)") == 2
    elif site == "label-verify":
        assert "Could not verify (2): i2, i4" in result
    else:
        for item_id in FAILED:
            assert f"{item_id}: <HttpError 429" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("site", list(SITES))
async def test_5xx_batch_parts_are_refetched_once_each(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    run, before, ok_body = SITES[site]
    backend = _error(503, "backendError")
    service, fake_http = _gmail(
        monkeypatch,
        [
            *before,
            _batch_response(_parts(503, backend, ok_body)),
            *[_json(200, ok_body % i) for i in FAILED],
        ],
    )

    result = await run(service)

    assert len(fake_http.requests) - len(before) == 1 + len(FAILED)
    assert "HttpError" not in result
    assert PER_MINUTE_LIMIT_HINT not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("site", list(SITES))
async def test_concurrency_refused_batch_parts_are_refetched_once_each(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """One request on its own gets past the concurrency limit; no 60 s hint."""
    run, before, ok_body = SITES[site]
    service, fake_http = _gmail(
        monkeypatch,
        [
            *before,
            _batch_response(_parts(429, CONCURRENCY_429, ok_body)),
            *[_json(200, ok_body % i) for i in FAILED],
        ],
    )

    result = await run(service)

    assert len(fake_http.requests) - len(before) == 1 + len(FAILED)
    assert "HttpError" not in result
    assert PER_MINUTE_LIMIT_HINT not in result
    assert CONCURRENCY_LIMIT_HINT not in result


@pytest.mark.asyncio
async def test_concurrency_refetch_that_fails_again_gets_the_concurrency_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fake_http = _gmail(
        monkeypatch,
        [
            _batch_response(_parts(429, CONCURRENCY_429, _METADATA)),
            *[_json(429, CONCURRENCY_429) for _ in FAILED],
        ],
    )

    result = await _content(service)

    assert len(fake_http.requests) == 1 + len(FAILED)
    assert CONCURRENCY_LIMIT_HINT in result
    assert PER_MINUTE_LIMIT_HINT not in result


@pytest.mark.asyncio
async def test_batch_refused_for_concurrency_falls_back_one_by_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fake_http = _gmail(
        monkeypatch,
        [_json(429, CONCURRENCY_429), *[_json(200, _METADATA % i) for i in IDS]],
    )

    result = await _content(service)

    assert len(fake_http.requests) == 1 + len(IDS)
    assert "HttpError" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("site", list(SITES))
async def test_concurrency_fallback_stops_at_the_per_minute_limit(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """No retry ladder per item, and nothing more is sent once the unit limit hits."""
    run, before, ok_body = SITES[site]
    service, fake_http = _gmail(
        monkeypatch,
        [
            *before,
            _json(429, CONCURRENCY_429),
            _json(200, ok_body % "i1"),
            _json(429, PER_MINUTE_429),
        ],
    )

    result = await run(service)

    assert len(fake_http.requests) - len(before) == 1 + 2
    assert PER_MINUTE_LIMIT_HINT in result
    if site == "search-headers":
        assert result.count("Headers: not fetched (Gmail rate limit or quota)") == 4
    elif site == "label-verify":
        assert "Could not verify (4): i2, i3, i4, i5" in result
    else:
        for item_id in IDS[1:]:
            assert f"{item_id}: <HttpError 429" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("site", list(SITES))
async def test_5xx_fallback_does_not_retry_the_per_minute_limit(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """After a 5xx batch failure, a per-minute refusal is neither retried nor followed."""
    run, before, _ = SITES[site]
    service, fake_http = _gmail(
        monkeypatch,
        [*before, _json(503, _error(503, "backendError")), _json(429, PER_MINUTE_429)],
    )

    result = await run(service)

    assert len(fake_http.requests) - len(before) == 1 + 1
    assert PER_MINUTE_LIMIT_HINT in result
    if site == "search-headers":
        assert result.count("Headers: not fetched (Gmail rate limit or quota)") == 5
    elif site == "label-verify":
        assert "Could not verify (5)" in result
    else:
        for item_id in IDS:
            assert f"{item_id}: <HttpError 429" in result


@pytest.mark.asyncio
async def test_5xx_fallback_still_retries_a_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _json(503, _error(503, "backendError"))
    service, fake_http = _gmail(
        monkeypatch,
        [backend, backend, *[_json(200, _METADATA % i) for i in IDS]],
    )

    result = await _content(service)

    assert len(fake_http.requests) == 1 + 1 + len(IDS)
    assert "HttpError" not in result


def test_daily_quota_mentioning_concurrency_is_not_a_concurrency_error() -> None:
    body = _google_error(429, "Too many concurrent requests for user.").replace(
        "rateLimitExceeded", "dailyLimitExceeded"
    )
    error = _raw_http_error(429, body)
    assert is_concurrency_limit_error(error) is False
    assert quota_error_hint(error) == EXHAUSTED_QUOTA_HINT


@pytest.mark.parametrize(
    ("body", "concurrency", "hint"),
    [
        (CONCURRENCY_429, True, CONCURRENCY_LIMIT_HINT),
        (PER_MINUTE_429, False, PER_MINUTE_LIMIT_HINT),
        (_error(429, "rateLimitExceeded"), False, PER_MINUTE_LIMIT_HINT),
    ],
    ids=["concurrency", "units-per-minute", "reason-only"],
)
def test_concurrency_is_told_apart_by_message(
    body: str, concurrency: bool, hint: str
) -> None:
    error = _raw_http_error(429, body)
    assert is_concurrency_limit_error(error) is concurrency
    assert is_per_minute_rate_limit_error(error) is True
    assert quota_error_hint(error) == hint


@pytest.mark.asyncio
async def test_concurrency_message_does_not_say_wait_60_seconds() -> None:
    @handle_http_errors("probe_tool", service_type="gmail")
    async def probe() -> None:
        raise _raw_http_error(429, CONCURRENCY_429)

    with pytest.raises(ToolError) as excinfo:
        await probe()

    message = str(excinfo.value)
    assert CONCURRENCY_LIMIT_HINT in message
    assert "60 seconds" not in message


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
        ("rateLimitExceeded", "Wait a full 60 seconds", "do not retry"),
        ("dailyLimitExceeded", "do not retry", "Wait a full 60 seconds"),
    ],
)
async def test_rate_limit_message_says_whether_to_retry(
    reason: str, expected: str, absent: str
) -> None:
    @handle_http_errors("probe_tool", service_type="gmail")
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
        (
            TOP_LEVEL_REASON % "rateLimitExceeded",
            "Wait a full 60 seconds",
            "do not retry",
        ),
        (STATUS_ONLY % 403, "Wait a full 60 seconds", "do not retry"),
        (
            TOP_LEVEL_REASON % "dailyLimitExceeded",
            "do not retry",
            "Wait a full 60 seconds",
        ),
    ],
    ids=["top-level-rate", "status-only", "top-level-daily"],
)
async def test_rate_limit_message_reads_every_body_shape(
    body: str, expected: str, absent: str
) -> None:
    @handle_http_errors("probe_tool", service_type="gmail")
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
    assert "Wait a full 60 seconds" in result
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
    assert "Wait a full 60 seconds" in result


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
    assert "Wait a full 60 seconds" not in result

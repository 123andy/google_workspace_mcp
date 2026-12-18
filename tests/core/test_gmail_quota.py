"""Pricing, response parsing and the per-user counter in core.gmail_quota."""

import asyncio
import logging
import threading
import time

import pytest

import core.gmail_quota as gq
from core.gmail_quota import (
    GmailUnitCounter,
    PartOutcome,
    error_reason,
    get_gmail_user_units_per_minute,
    is_gmail_quota_meter_enabled,
    parse_batch_response,
    price_batch,
    price_request,
)

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


@pytest.mark.parametrize(
    ("method", "uri", "expected"),
    [
        ("GET", f"{BASE}/messages/abc?alt=json", ("messages.get", 60)),
        ("GET", f"{BASE}/messages/abc?format=full&alt=json", ("messages.get", 60)),
        ("GET", f"{BASE}/messages/abc?format=raw", ("messages.get", 60)),
        ("GET", f"{BASE}/messages/abc?format=metadata", ("messages.get", 20)),
        ("GET", f"{BASE}/messages/abc?format=minimal", ("messages.get", 20)),
        ("GET", f"{BASE}/threads/t1?alt=json", ("threads.get", 120)),
        ("GET", f"{BASE}/threads/t1?format=metadata", ("threads.get", 40)),
        ("GET", f"{BASE}/drafts/d1", ("drafts.get", 60)),
        ("GET", f"{BASE}/messages?q=x", ("messages.list", 5)),
        ("GET", f"{BASE}/threads", ("threads.list", 10)),
        ("GET", f"{BASE}/messages/m/attachments/a", ("messages.attachments.get", 20)),
        ("POST", f"{BASE}/messages/m/modify", ("messages.modify", 5)),
        ("POST", f"{BASE}/messages/batchModify", ("messages.batchModify", 50)),
        ("POST", f"{BASE}/messages/send", ("messages.send", 100)),
        (
            "POST",
            "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=multipart",
            ("messages.send", 100),
        ),
        ("POST", f"{BASE}/drafts", ("drafts.create", 10)),
        ("PUT", f"{BASE}/drafts/d1", ("drafts.update", 15)),
        ("POST", f"{BASE}/drafts/send", ("drafts.send", 100)),
        ("GET", f"{BASE}/labels", ("labels.list", 1)),
        ("GET", f"{BASE}/labels/L1", ("labels.get", 1)),
        ("POST", f"{BASE}/labels", ("labels.create", 5)),
        ("PATCH", f"{BASE}/labels/L1", ("labels.patch", 5)),
        ("DELETE", f"{BASE}/labels/L1", ("labels.delete", 5)),
        ("GET", f"{BASE}/settings/sendAs", ("settings.sendAs.list", 1)),
        ("GET", f"{BASE}/profile", ("getProfile", 1)),
    ],
)
def test_price_request(method: str, uri: str, expected: tuple[str, int]) -> None:
    priced = price_request(method, uri)
    assert (priced.method, priced.units) == expected


def test_unknown_requests_are_charged_conservatively(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="core.gmail_quota"):
        priced = price_request("GET", f"{BASE}/nonsense/secret-id-123/deeper")
        price_request("GET", f"{BASE}/nonsense/secret-id-456/deeper")
    assert priced.units == gq.UNKNOWN_METHOD_UNITS
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) <= 1  # once per shape
    assert all("secret-id" not in w for w in warnings)


def test_methods_without_a_published_cost_are_charged_conservatively() -> None:
    priced = price_request("GET", f"{BASE}/settings/language")
    assert priced == gq.PricedRequest("settings.getLanguage", gq.UNKNOWN_METHOD_UNITS)


BATCH_BODY = (
    "--===============1==\n"
    "Content-Type: application/http\n"
    "Content-Transfer-Encoding: binary\n"
    "MIME-Version: 1.0\n"
    "Content-ID: <x+0>\n\n"
    "GET /gmail/v1/users/me/messages/m1?format=metadata&alt=json HTTP/1.1\n"
    "Host: gmail.googleapis.com\n\n\n"
    "--===============1==\n"
    "Content-Type: application/http\n"
    "Content-ID: <x+1>\n\n"
    "GET /gmail/v1/users/me/messages/m2?alt=json HTTP/1.1\n"
    "Host: gmail.googleapis.com\n\n\n"
    "--===============1==\n"
    "Content-Type: application/http\n"
    "Content-ID: <x+2>\n\n"
    "POST /gmail/v1/users/me/messages/m3/modify?alt=json HTTP/1.1\n"
    "Content-Type: application/json\n"
    "Host: gmail.googleapis.com\n\n"
    '{"addLabelIds": ["L"]}\n'
    "--===============1==--"
)


def test_price_batch_prices_each_part() -> None:
    priced = price_batch(BATCH_BODY)
    assert [(p.method, p.units) for p in priced] == [
        ("messages.get", 20),
        ("messages.get", 60),
        ("messages.modify", 5),
    ]
    assert price_batch(BATCH_BODY.encode()) == priced
    assert price_batch(None) == []


def _part(status_line: str, body: str = "{}") -> str:
    return (
        "--batch_abc\r\nContent-Type: application/http\r\n"
        "Content-ID: <response-x+1>\r\n\r\n"
        f"{status_line}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{body}\r\n"
    )


def _error(code: int, reason: str, status: str = "RESOURCE_EXHAUSTED") -> str:
    return (
        f'{{"error": {{"code": {code}, "message": "m", '
        f'"errors": [{{"reason": "{reason}", "domain": "usageLimits"}}], '
        f'"status": "{status}"}}}}'
    )


def test_parse_batch_response_reads_each_part_status_and_reason() -> None:
    content = (
        _part("HTTP/1.1 200 OK", '{"id": "m1"}')
        + _part("HTTP/1.1 429 Too Many Requests", _error(429, "rateLimitExceeded"))
        + _part("HTTP/1.1 403 Forbidden", _error(403, "dailyLimitExceeded"))
        + "--batch_abc--\r\n"
    )
    outcomes = parse_batch_response(
        "multipart/mixed; boundary=batch_abc", content.encode()
    )
    assert outcomes == [
        PartOutcome(200, None),
        PartOutcome(429, "rateLimitExceeded"),
        PartOutcome(403, "dailyLimitExceeded"),
    ]


def test_parse_batch_response_tolerates_garbage() -> None:
    assert parse_batch_response(None, b"x") is None
    assert parse_batch_response("application/json", b"{}") is None


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (_error(429, "rateLimitExceeded").encode(), "rateLimitExceeded"),
        ('{"error": {"status": "RESOURCE_EXHAUSTED"}}', "RESOURCE_EXHAUSTED"),
        ('[{"error": {"errors": [{"reason": "backendError"}]}}]', "backendError"),
        (b"not json", None),
        ("{}", None),
    ],
)
def test_error_reason(content: object, expected: object) -> None:
    assert error_reason(content) == expected


def test_settings_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(gq.UNITS_PER_MINUTE_ENV, raising=False)
    monkeypatch.delenv(gq.METER_ENV, raising=False)
    assert get_gmail_user_units_per_minute() == 6000
    assert is_gmail_quota_meter_enabled() is True

    monkeypatch.setenv(gq.UNITS_PER_MINUTE_ENV, " 15000 ")
    monkeypatch.setenv(gq.METER_ENV, "false")
    assert get_gmail_user_units_per_minute() == 15000
    assert is_gmail_quota_meter_enabled() is False

    monkeypatch.setenv(gq.UNITS_PER_MINUTE_ENV, "0")
    with pytest.raises(ValueError, match=gq.UNITS_PER_MINUTE_ENV):
        get_gmail_user_units_per_minute()
    monkeypatch.setenv(gq.METER_ENV, "maybe")
    with pytest.raises(ValueError, match=gq.METER_ENV):
        is_gmail_quota_meter_enabled()


def test_memory_counter_is_per_user_and_thread_safe() -> None:
    counter = GmailUnitCounter()
    results: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(100):
            total = counter.add("a@example.com", 5)
            with lock:
                results.append(total)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Every reservation saw a distinct running total: none were lost.
    assert sorted(results) == list(range(5, 2001, 5))
    assert counter.add("b@example.com", 7) == 7


class _LoopThread:
    """An event loop on its own thread, standing in for the server's loop."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join()
        self.loop.close()


class _SharedBackend:
    """Async counter like the Postgres one: concurrent adds serialise on the loop."""

    name = "fake"

    def __init__(self, delay: float = 0.0) -> None:
        self.totals: dict[str, int] = {}
        self.delay = delay
        self.calls = 0

    async def prepare(self) -> None:
        return None

    async def add(self, user: str, units: int) -> int:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        self.totals[user] = self.totals.get(user, 0) + units
        return self.totals[user]


@pytest.fixture
def loop_thread():
    runner = _LoopThread()
    yield runner
    runner.close()


def test_two_concurrent_reservers_get_distinct_totals(loop_thread: _LoopThread) -> None:
    backend = _SharedBackend(delay=0.01)
    counter = GmailUnitCounter(backend, loop_thread.loop)
    results: list[int] = []
    barrier = threading.Barrier(2)

    def reserve() -> None:
        barrier.wait()
        results.append(counter.add("a@example.com", 60))

    threads = [threading.Thread(target=reserve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [60, 120]


def test_slow_counter_times_out_and_warns_once(
    loop_thread: _LoopThread, caplog: pytest.LogCaptureFixture
) -> None:
    counter = GmailUnitCounter(_SharedBackend(delay=5), loop_thread.loop, timeout=0.05)
    with caplog.at_level(logging.WARNING, logger="core.gmail_quota"):
        started = time.monotonic()
        assert counter.add("a@example.com", 5) is None
        assert counter.add("a@example.com", 5) is None
        assert time.monotonic() - started < 2
    assert len([r for r in caplog.records if "took over" in r.getMessage()]) == 1


def test_failing_counter_returns_none(loop_thread: _LoopThread) -> None:
    class Broken(_SharedBackend):
        async def add(self, user: str, units: int) -> int:
            raise ConnectionError("db down")

    assert GmailUnitCounter(Broken(), loop_thread.loop).add("a@example.com", 5) is None


@pytest.mark.asyncio
async def test_never_blocks_the_event_loop_thread() -> None:
    """Called on a loop thread, the counter must not wait on that same loop."""
    backend = _SharedBackend()
    counter = GmailUnitCounter(backend, asyncio.get_running_loop(), timeout=5)

    started = time.monotonic()
    assert counter.add("a@example.com", 5) is None
    assert time.monotonic() - started < 0.5
    await asyncio.sleep(0)
    assert backend.calls == 0


@pytest.mark.asyncio
async def test_start_uses_memory_without_a_shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gq, "get_configured_kv_store", lambda: None)
    try:
        counter = await gq.start_gmail_quota_meter()
        assert counter.backend_name == "memory"
        assert gq.get_gmail_unit_counter() is counter
    finally:
        gq.stop_gmail_quota_meter()


@pytest.mark.asyncio
async def test_start_rejects_invalid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gq.UNITS_PER_MINUTE_ENV, "lots")
    with pytest.raises(ValueError):
        await gq.start_gmail_quota_meter()


class _RacingPool:
    """A pool where the table is missing and another replica creates it first."""

    def __init__(self, create_error: type[BaseException]) -> None:
        self.create_error = create_error
        self.inserts = 0
        self.creates = 0

    async def execute(self, statement: str, *args: object) -> str:
        assert statement.startswith("CREATE TABLE IF NOT EXISTS")
        self.creates += 1
        raise self.create_error("duplicate key value violates unique constraint")

    async def fetchval(self, statement: str, *args: object) -> int:
        import asyncpg

        self.inserts += 1
        if self.inserts == 1:
            raise asyncpg.exceptions.UndefinedTableError("relation does not exist")
        return 7


@pytest.mark.asyncio
@pytest.mark.parametrize("error_name", ["UniqueViolationError", "DuplicateTableError"])
async def test_counter_table_created_concurrently_by_another_replica(
    monkeypatch: pytest.MonkeyPatch, error_name: str
) -> None:
    asyncpg = pytest.importorskip("asyncpg")
    from core.storage_postgres import SweepingPostgreSQLStore

    store = SweepingPostgreSQLStore(
        url="postgresql://unused/db", table_name="kv", sweep_interval_seconds=0
    )
    pool = _RacingPool(getattr(asyncpg.exceptions, error_name))

    async def no_setup() -> None:
        return None

    monkeypatch.setattr(store, "setup", no_setup)
    monkeypatch.setattr(store, "_pool", pool)

    assert await store.add_minute_units("units", "a@example.com", 7) == 7
    assert (pool.creates, pool.inserts) == (1, 2)


def test_meter_faults_log_a_traceback_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gq._meter_last_warning.clear()
    with caplog.at_level(logging.DEBUG, logger="core.gmail_quota"):
        for _ in range(2):
            try:
                raise RuntimeError("meter bug")
            except RuntimeError as exc:
                gq._warn_meter_fault("testing", exc)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(warnings) == 1  # once a minute
    assert "meter bug" not in warnings[0].getMessage()  # type only
    assert len(debugs) == 2 and all(r.exc_info for r in debugs)


def test_counter_failures_log_a_traceback_at_debug(
    loop_thread: "_LoopThread", caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(_SharedBackend):
        async def add(self, user: str, units: int) -> int:
            raise ConnectionError("db down at 10.0.0.5")

    counter = GmailUnitCounter(Broken(), loop_thread.loop)
    with caplog.at_level(logging.DEBUG, logger="core.gmail_quota"):
        assert counter.add("a@example.com", 5) is None

    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "10.0.0.5" not in warning.getMessage()
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in caplog.records)

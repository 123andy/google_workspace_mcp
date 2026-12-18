"""Gmail per-user quota metering: price each request, count units per user per minute.

Gmail charges every API method a number of quota units and limits each user to
``WORKSPACE_MCP_GMAIL_USER_UNITS_PER_MINUTE`` (Google's default is 6,000) units a
minute, shared by every replica and both OAuth clients of a project. Each inner
request of an HTTP batch is charged separately, and rejected (4xx) requests are
still charged. Unit costs:
https://developers.google.com/workspace/gmail/api/guides/quotas

The credentialed transport (``auth.google_auth``) calls ``meter_gmail_request``
for every request to ``gmail.googleapis.com``. It prices the request (each part of
a batch), adds the units to the user's shared counter for the current minute,
sends the request, reads the status and Google's error reason (per part for a
batch, whose outer status is 200 even when parts were rejected), and logs one
``[GMAIL_QUOTA]`` line. A batch with rejected parts also logs a
``[GMAIL_QUOTA_PARTS]`` line counting each part status and reason. Neither line
carries message content, subjects, queries or IDs.

The meter only observes: it never delays or blocks a request. The counter lives
in the shared store ``core.storage`` selects (a Postgres table or Valkey keys),
else in process memory. It is called from the worker thread running the request
and waits a bounded time for the event loop; on any failure the line logs
``minute_units=-`` and the request goes ahead.

This module imports nothing from ``auth`` or ``core.utils``, so both can import it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from email.parser import FeedParser
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, TypeVar
from urllib.parse import parse_qs, urlparse

import googleapiclient

from core.context import get_current_tool_name
from core.storage import get_configured_kv_store

logger = logging.getLogger(__name__)

UNITS_PER_MINUTE_ENV = "WORKSPACE_MCP_GMAIL_USER_UNITS_PER_MINUTE"
METER_ENV = "WORKSPACE_MCP_GMAIL_QUOTA_METER"
DEFAULT_USER_UNITS_PER_MINUTE = 6000
DEFAULT_METER_ENABLED = True

LOG_PREFIX = "[GMAIL_QUOTA]"
PARTS_LOG_PREFIX = "[GMAIL_QUOTA_PARTS]"
# Startup and fault messages, kept apart so request lines can be counted.
NOTICE_PREFIX = "[GMAIL_QUOTA_NOTICE]"

GMAIL_HOST = "gmail.googleapis.com"
COUNTER_TABLE = "workspace_mcp_gmail_units"
_VALKEY_KEY_PREFIX = "workspace_mcp:gmail_units"
_VALKEY_TTL_SECONDS = 120
COUNTER_TIMEOUT_SECONDS = 1.0
_WARN_INTERVAL_SECONDS = 60.0

# Methods Google does not list are charged this much, so they are never undercounted.
UNKNOWN_METHOD_UNITS = 100

# Units per method, keyed by the discovery id without the ``gmail.users.`` prefix.
# ``patch`` methods are priced as the ``update`` they are partial forms of.
METHOD_UNITS: dict[str, int] = {
    "getProfile": 1,
    "stop": 50,
    "watch": 100,
    "drafts.create": 10,
    "drafts.delete": 10,
    "drafts.get": 20,
    "drafts.list": 5,
    "drafts.send": 100,
    "drafts.update": 15,
    "history.list": 2,
    "labels.create": 5,
    "labels.delete": 5,
    "labels.get": 1,
    "labels.list": 1,
    "labels.update": 5,
    "labels.patch": 5,
    "messages.attachments.get": 20,
    "messages.batchDelete": 50,
    "messages.batchModify": 50,
    "messages.delete": 10,
    "messages.get": 20,
    "messages.import": 25,
    "messages.insert": 25,
    "messages.list": 5,
    "messages.modify": 5,
    "messages.send": 100,
    "messages.trash": 20,
    "messages.untrash": 5,
    "settings.delegates.create": 100,
    "settings.delegates.delete": 5,
    "settings.delegates.get": 1,
    "settings.delegates.list": 1,
    "settings.filters.create": 5,
    "settings.filters.delete": 5,
    "settings.filters.get": 1,
    "settings.filters.list": 1,
    "settings.forwardingAddresses.create": 100,
    "settings.forwardingAddresses.delete": 5,
    "settings.forwardingAddresses.get": 1,
    "settings.forwardingAddresses.list": 1,
    "settings.getAutoForwarding": 1,
    "settings.getImap": 1,
    "settings.getPop": 1,
    "settings.getVacation": 1,
    "settings.sendAs.create": 100,
    "settings.sendAs.delete": 5,
    "settings.sendAs.get": 1,
    "settings.sendAs.list": 1,
    "settings.sendAs.update": 100,
    "settings.sendAs.patch": 100,
    "settings.sendAs.verify": 100,
    "settings.updateAutoForwarding": 5,
    "settings.updateImap": 5,
    "settings.updatePop": 100,
    "settings.updateVacation": 5,
    "threads.delete": 20,
    "threads.get": 40,
    "threads.list": 10,
    "threads.modify": 10,
    "threads.trash": 20,
    "threads.untrash": 10,
}

# Reads that cost three times as much unless ``format`` omits the body. An
# absent ``format`` means ``full``.
FULL_FORMAT_UNITS: dict[str, int] = {
    "drafts.get": 60,
    "messages.get": 60,
    "threads.get": 120,
}
_BODYLESS_FORMATS = frozenset({"metadata", "minimal"})

# A batch body carries each inner request as ``METHOD path?query HTTP/1.1``.
_BATCH_REQUEST_LINE = re.compile(
    r"^(GET|POST|PUT|PATCH|DELETE) (\S+) HTTP/1\.1\r?$", re.MULTILINE
)
_UPLOAD_PREFIXES = ("/upload/", "/resumable/upload/")
_LOG_TOKEN = re.compile(r"[^A-Za-z0-9_.:@+-]")

T = TypeVar("T")


@dataclass(frozen=True)
class PricedRequest:
    """One Gmail API method call and the units Google charges for it."""

    method: str
    units: int


@dataclass(frozen=True)
class PartOutcome:
    """Status and Google error reason of one request (or one batch part)."""

    status: int
    reason: Optional[str]


# --- Configuration -------------------------------------------------------------------


def get_gmail_user_units_per_minute() -> int:
    """Per-user Gmail units per minute the project is granted.

    Unset or empty → ``DEFAULT_USER_UNITS_PER_MINUTE``; anything but a positive
    integer raises, so a misconfigured deployment fails at startup.
    """
    raw = os.getenv(UNITS_PER_MINUTE_ENV, "").strip()
    if not raw:
        return DEFAULT_USER_UNITS_PER_MINUTE
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(
            f"{UNITS_PER_MINUTE_ENV} must be a positive integer, got {raw!r}"
        )
    return value


def is_gmail_quota_meter_enabled() -> bool:
    """Whether Gmail requests are metered. Unset → on; invalid values raise."""
    raw = os.getenv(METER_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_METER_ENABLED
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{METER_ENV} must be true or false, got {raw!r}")


def _lenient(getter: Callable[[], T], default: T) -> T:
    """Read a setting on the request path: startup already rejected bad values."""
    try:
        return getter()
    except ValueError:
        return default


# --- Pricing ---------------------------------------------------------------------------


def is_gmail_uri(uri: str) -> bool:
    """True for requests Gmail charges quota for (gmail.googleapis.com only)."""
    return urlparse(uri).hostname == GMAIL_HOST


def is_batch_uri(uri: str) -> bool:
    path = urlparse(uri).path
    return path == "/batch" or path.startswith("/batch/")


@lru_cache(maxsize=1)
def _method_patterns() -> tuple[tuple[str, re.Pattern[str], str], ...]:
    """(HTTP method, path regex, method name) for every Gmail method.

    Built from the discovery document bundled with googleapiclient, so the paths
    are the ones the client sends. Literal paths sort before templated ones.
    """
    document = (
        Path(googleapiclient.__file__).parent
        / "discovery_cache"
        / "documents"
        / "gmail.v1.json"
    )
    try:
        discovery = json.loads(document.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(f"{NOTICE_PREFIX} Gmail discovery document unreadable: {exc}")
        return ()

    entries: list[tuple[int, str, re.Pattern[str], str]] = []

    def walk(resource: dict[str, Any]) -> None:
        for method in resource.get("methods", {}).values():
            path = method.get("flatPath") or method.get("path", "")
            parts = re.split(r"(\{[^}]+\})", path)
            regex = "".join(
                "[^/]+" if part.startswith("{") else re.escape(part) for part in parts
            )
            name = method["id"].removeprefix("gmail.users.")
            entries.append(
                (
                    path.count("{"),
                    method["httpMethod"],
                    re.compile(f"^/{regex}$"),
                    name,
                )
            )
        for child in resource.get("resources", {}).values():
            walk(child)

    walk(discovery)
    entries.sort(key=lambda entry: entry[0])
    return tuple((http, pattern, name) for _, http, pattern, name in entries)


_warned_unpriced: set[str] = set()
_warned_lock = threading.Lock()


def _warn_once(key: str, message: str) -> None:
    with _warned_lock:
        if key in _warned_unpriced:
            return
        _warned_unpriced.add(key)
    logger.warning(message)


def _match_method(http_method: str, path: str) -> Optional[str]:
    for prefix in _UPLOAD_PREFIXES:
        if path.startswith(prefix):
            path = "/" + path[len(prefix) :]
            break
    http_method = http_method.upper()
    for candidate_method, pattern, name in _method_patterns():
        if candidate_method == http_method and pattern.match(path):
            return name
    return None


def price_request(http_method: str, uri: str) -> PricedRequest:
    """Name the Gmail method a request calls and the units it costs."""
    parsed = urlparse(uri)
    name = _match_method(http_method, parsed.path)
    if name is None:
        # The path carries IDs, so only its shape is logged.
        depth = parsed.path.count("/")
        _warn_once(
            f"path:{http_method}:{depth}",
            f"{NOTICE_PREFIX} Unrecognised Gmail request ({http_method.upper()}, "
            f"{depth} path segments); charging {UNKNOWN_METHOD_UNITS} units",
        )
        return PricedRequest("unknown", UNKNOWN_METHOD_UNITS)
    units = METHOD_UNITS.get(name)
    if units is None:
        _warn_once(
            f"method:{name}",
            f"{NOTICE_PREFIX} No published unit cost for Gmail {name}; "
            f"charging {UNKNOWN_METHOD_UNITS} units",
        )
        return PricedRequest(name, UNKNOWN_METHOD_UNITS)
    if name in FULL_FORMAT_UNITS:
        message_format = parse_qs(parsed.query).get("format", ["full"])[0]
        if message_format not in _BODYLESS_FORMATS:
            units = FULL_FORMAT_UNITS[name]
    return PricedRequest(name, units)


def price_batch(body: Any) -> list[PricedRequest]:
    """Price every inner request of a Gmail HTTP batch body."""
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")
    if not isinstance(body, str):
        return []
    return [
        price_request(method, f"https://{GMAIL_HOST}{target}")
        for method, target in _BATCH_REQUEST_LINE.findall(body)
    ]


# --- Response parsing ------------------------------------------------------------------


def error_reason(content: Any) -> Optional[str]:
    """Google's machine-readable reason from an error body (e.g. ``rateLimitExceeded``)."""
    if isinstance(content, (bytes, bytearray)):
        content = content.decode("utf-8", errors="replace")
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None
    if isinstance(error.get("reason"), str):
        return error["reason"]
    for key in ("errors", "details"):
        items = error.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                return item["reason"]
    status = error.get("status")
    return status if isinstance(status, str) else None


def parse_batch_response(
    content_type: Optional[str], content: Any
) -> Optional[list[PartOutcome]]:
    """Each part's status and error reason, or None if the body can't be parsed.

    Parsed the way googleapiclient's BatchHttpRequest parses it: a multipart/mixed
    body whose parts each start with their own ``HTTP/1.1 <status>`` line.
    """
    if not content_type:
        return None
    if isinstance(content, (bytes, bytearray)):
        content = content.decode("utf-8", errors="replace")
    if not isinstance(content, str):
        return None
    try:
        parser = FeedParser()
        parser.feed(f"content-type: {content_type}\r\n\r\n{content}")
        message = parser.close()
        if not message.is_multipart():
            return None
        parts = message.get_payload()
    except (IndexError, ValueError, TypeError, AttributeError):
        return None
    if not isinstance(parts, list):
        return None
    return [_part_outcome(part) for part in parts]


def _part_outcome(part: Any) -> PartOutcome:
    """One batch part's outcome; ``status=0`` when the part can't be read."""
    try:
        payload = part.get_payload()
        status_line, _, rest = payload.partition("\n")
        status = int(status_line.split(" ", 2)[1])
        body = re.split(r"\r?\n\r?\n", rest, maxsplit=1)
        reason = error_reason(body[1]) if status >= 400 and len(body) > 1 else None
        return PartOutcome(status, reason)
    except Exception:
        return PartOutcome(0, None)


# Reasons for limits that reset within a minute, so a short wait and one retry
# can succeed. Google also reports per-user concurrency this way.
PER_MINUTE_RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
)
# Reasons for quotas that a retry this minute cannot fix (daily, storage).
EXHAUSTED_QUOTA_REASONS = frozenset(
    {
        "dailyLimitExceeded",
        "dailyLimitExceededUnreg",
        "quotaExceeded",
        "storageQuotaExceeded",
    }
)


def is_per_minute_rate_limit_error(error: Any) -> bool:
    """True for an HttpError that a retry after a short wait can fix.

    A 429, or a 403 whose reason is a per-minute rate limit. A 403 with only
    ``RESOURCE_EXHAUSTED`` (no reason) counts too: Google sends that status for
    ordinary per-minute limits as well. Daily and storage quota errors are not:
    retrying them only spends more of the minute's units.
    """
    status = getattr(getattr(error, "resp", None), "status", None)
    try:
        status = int(status)
    except (TypeError, ValueError):
        return False
    reason = error_reason(getattr(error, "content", None))
    if reason in EXHAUSTED_QUOTA_REASONS:
        return False
    if status == 429:
        return True
    return status == 403 and (
        reason in PER_MINUTE_RATE_LIMIT_REASONS or reason == "RESOURCE_EXHAUSTED"
    )


CONCURRENCY_LIMIT_MESSAGE = "too many concurrent requests for user"


def is_concurrency_limit_error(error: Any) -> bool:
    """True for a 403/429 refused for Gmail's per-user concurrency limit.

    Google gives these the same ``rateLimitExceeded`` reason as the per-minute
    unit limit, so only the message tells them apart ("Too many concurrent
    requests for user" against "Quota exceeded for quota metric ... per
    minute per user"). One request on its own, moments later, usually succeeds.
    A daily or storage quota reason wins over the message.
    """
    status = getattr(getattr(error, "resp", None), "status", None)
    if str(status) not in ("403", "429"):
        return False
    content = getattr(error, "content", None)
    if isinstance(content, (bytes, bytearray)):
        content = content.decode("utf-8", errors="replace")
    if not isinstance(content, str) or CONCURRENCY_LIMIT_MESSAGE not in content.lower():
        return False
    return not is_exhausted_quota_error(error)


def is_exhausted_quota_error(error: Any) -> bool:
    """True for an HttpError from a daily or storage quota: no retry can succeed."""
    status = getattr(getattr(error, "resp", None), "status", None)
    if str(status) not in ("403", "429"):
        return False
    return error_reason(getattr(error, "content", None)) in EXHAUSTED_QUOTA_REASONS


def blocks_further_requests(error: Any) -> bool:
    """True when the next Gmail requests for this user would be refused too.

    The per-minute unit limit (until the rolling window clears) or an exhausted
    daily or storage quota. Not the concurrency limit: one request at a time
    gets past that.
    """
    if is_exhausted_quota_error(error):
        return True
    return is_per_minute_rate_limit_error(error) and not is_concurrency_limit_error(
        error
    )


PER_MINUTE_LIMIT_HINT = (
    "Gmail's per-user limit behaves like a rolling 60-second window; a new minute "
    "does not reset it. LLM: Wait a full 60 seconds before retrying, then request "
    "fewer messages per call and avoid parallel Gmail calls."
)
CONCURRENCY_LIMIT_HINT = (
    "Gmail refused this because too many requests for this user ran at once. "
    "LLM: Retry after a few seconds, without running Gmail calls in parallel."
)
EXHAUSTED_QUOTA_HINT = (
    "This is a daily or storage quota, so retrying soon will not help. "
    "LLM: Tell the user; do not retry."
)


def quota_error_hint(error: Any) -> Optional[str]:
    """What an agent should do about a rate-limit or quota error; None for others."""
    if is_concurrency_limit_error(error):
        return CONCURRENCY_LIMIT_HINT
    if is_per_minute_rate_limit_error(error):
        return PER_MINUTE_LIMIT_HINT
    if is_exhausted_quota_error(error):
        return EXHAUSTED_QUOTA_HINT
    return None


# --- Per-user per-minute counter -------------------------------------------------------


class _AsyncCounter(Protocol):
    name: str

    async def prepare(self) -> None: ...

    async def add(self, user: str, units: int) -> int: ...


class _PostgresCounter:
    name = "postgres"

    def __init__(self, store: Any) -> None:
        self._store = store

    async def prepare(self) -> None:
        await self._store.ensure_minute_counter_table(COUNTER_TABLE)

    async def add(self, user: str, units: int) -> int:
        return await self._store.add_minute_units(COUNTER_TABLE, user, units)


class _ValkeyCounter:
    name = "valkey"

    def __init__(self, store: Any) -> None:
        self._store = store

    async def prepare(self) -> None:
        return None

    async def add(self, user: str, units: int) -> int:
        # Valkey has no shared clock here, so the minute is the pod's.
        minute = int(time.time() // 60)
        key = f"{_VALKEY_KEY_PREFIX}:{user}:{minute}"
        return await self._store.increment_with_expiry(key, units, _VALKEY_TTL_SECONDS)


class _MemoryCounter:
    """This process's count only: used when no shared store is configured."""

    name = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._minute: Optional[int] = None
        self._units: dict[str, int] = {}

    def add(self, user: str, units: int) -> int:
        minute = int(time.time() // 60)
        with self._lock:
            if minute != self._minute:
                self._minute = minute
                self._units = {}
            total = self._units.get(user, 0) + units
            self._units[user] = total
            return total


class GmailUnitCounter:
    """Adds a user's units to the current minute and returns their running total.

    With a shared backend the coroutine runs on the server's event loop (where the
    store's connection pool lives); the calling worker thread waits at most
    ``COUNTER_TIMEOUT_SECONDS``. Called on an event-loop thread it would block that
    loop, so it returns None there instead.
    """

    def __init__(
        self,
        backend: Optional[_AsyncCounter] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        timeout: float = COUNTER_TIMEOUT_SECONDS,
    ) -> None:
        self._backend = backend
        self._loop = loop
        self._timeout = timeout
        self._memory = _MemoryCounter()
        self._last_warning: dict[str, float] = {}
        self._warning_lock = threading.Lock()

    @property
    def backend_name(self) -> str:
        return self._backend.name if self._backend else self._memory.name

    def _warn(self, kind: str, message: str) -> None:
        now = time.monotonic()
        with self._warning_lock:
            last = self._last_warning.get(kind)
            if last is not None and now - last < _WARN_INTERVAL_SECONDS:
                return
            self._last_warning[kind] = now
        logger.warning(message)

    def add(self, user: str, units: int) -> Optional[int]:
        """Add and wait for the running total (``submit`` then ``result``)."""
        return self.submit(user, units).result()

    def submit(self, user: str, units: int) -> "Reservation":
        """Start adding ``units``; collect the total later with ``result()``.

        The shared counter's round trip runs on the server loop while the
        caller's Gmail request is in flight, so it adds no latency unless it
        is slower than the request.
        """
        if self._backend is None:
            return Reservation(self, value=self._memory.add(user, units))
        loop = self._loop
        if loop is None or loop.is_closed():
            self._warn(
                "no-loop", f"{NOTICE_PREFIX} counter has no event loop; not counted"
            )
            return Reservation(self)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self._warn(
                "loop-thread",
                f"{NOTICE_PREFIX} Gmail request made on an event-loop thread; not counted",
            )
            return Reservation(self)
        future = asyncio.run_coroutine_threadsafe(self._backend.add(user, units), loop)
        return Reservation(
            self, future=future, deadline=time.monotonic() + self._timeout
        )

    def _collect(
        self, future: concurrent.futures.Future, deadline: float
    ) -> Optional[int]:
        backend = self._backend.name if self._backend else "counter"
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except concurrent.futures.TimeoutError:
            future.cancel()
            self._warn(
                "timeout",
                f"{NOTICE_PREFIX} {backend} counter took over {self._timeout:g}s; "
                "request not counted",
            )
        except Exception as exc:
            self._warn(
                "error",
                f"{NOTICE_PREFIX} {backend} counter failed ({type(exc).__name__}); "
                "request not counted",
            )
            # Every time, with the traceback, for diagnosing a recurring failure.
            logger.debug(f"{NOTICE_PREFIX} {backend} counter failure", exc_info=exc)
        return None


class Reservation:
    """A pending (or settled) addition to a user's per-minute count."""

    def __init__(
        self,
        counter: GmailUnitCounter,
        *,
        value: Optional[int] = None,
        future: Optional[concurrent.futures.Future] = None,
        deadline: float = 0.0,
    ) -> None:
        self._counter = counter
        self._value = value
        self._future = future
        self._deadline = deadline

    def result(self) -> Optional[int]:
        """The user's running total, or None if it could not be had in time."""
        if self._future is not None:
            self._value = self._counter._collect(self._future, self._deadline)
            self._future = None
        return self._value


_counter = GmailUnitCounter()


def get_gmail_unit_counter() -> GmailUnitCounter:
    return _counter


def set_gmail_unit_counter(counter: GmailUnitCounter) -> None:
    global _counter
    _counter = counter


def _shared_counter_backend() -> Optional[_AsyncCounter]:
    configured = get_configured_kv_store()
    if configured is None:
        return None
    if configured.backend == "postgres":
        return _PostgresCounter(configured.store)
    if configured.backend == "valkey":
        return _ValkeyCounter(configured.store)
    return None


async def start_gmail_quota_meter() -> GmailUnitCounter:
    """Validate the settings and attach the counter to the running event loop.

    Must run on the server's event loop (a lifespan). Uses the shared store
    ``core.storage`` selects; otherwise, or when metering is off, process memory.
    """
    limit = get_gmail_user_units_per_minute()
    enabled = is_gmail_quota_meter_enabled()
    backend = _shared_counter_backend() if enabled else None
    if backend is not None:
        try:
            await backend.prepare()
        except Exception as exc:
            # The statement is idempotent and retried implicitly: every add
            # reports its own failure, so a database that comes up later works.
            logger.warning(
                f"{NOTICE_PREFIX} could not prepare the {backend.name} counter "
                f"({type(exc).__name__}); it is created on first use instead"
            )
    counter = GmailUnitCounter(backend, asyncio.get_running_loop())
    set_gmail_unit_counter(counter)
    logger.info(
        f"{NOTICE_PREFIX} metering {'on' if enabled else 'off'}; "
        f"counter={counter.backend_name} limit={limit} units/user/minute"
    )
    return counter


def stop_gmail_quota_meter() -> None:
    """Detach from the event loop that is shutting down."""
    set_gmail_unit_counter(GmailUnitCounter())


# --- The metered request ---------------------------------------------------------------


def _token(value: Optional[Any]) -> str:
    """A log field value: never empty, never containing spaces or ``=``."""
    if value is None or value == "":
        return "-"
    return _LOG_TOKEN.sub("_", str(value))[:120]


def _method_label(priced: list[PricedRequest], batch: bool) -> str:
    if not batch:
        return priced[0].method if priced else "unknown"
    names = sorted({p.method for p in priced}) or ["empty"]
    return f"batch:{'+'.join(names)}"


_meter_warning_lock = threading.Lock()
_meter_last_warning: dict[str, float] = {}


def _warn_meter_fault(stage: str, exc: BaseException) -> None:
    """Log a metering bug at most once a minute per stage; never raise.

    The traceback goes to DEBUG every time, so a recurring bug can be traced.
    """
    logger.debug(f"{NOTICE_PREFIX} metering fault while {stage}", exc_info=exc)
    now = time.monotonic()
    with _meter_warning_lock:
        last = _meter_last_warning.get(stage)
        if last is not None and now - last < _WARN_INTERVAL_SECONDS:
            return
        _meter_last_warning[stage] = now
    logger.warning(
        f"{NOTICE_PREFIX} metering failed while {stage} ({type(exc).__name__}); "
        "request unaffected"
    )


@dataclass
class _Metered:
    user_key: Optional[str]
    batch: bool
    priced: list[PricedRequest]
    units: int
    reservation: Optional[Reservation]
    fields: str
    limit: int


def _prepare(user: Optional[str], http_method: str, uri: str, body: Any) -> _Metered:
    batch = is_batch_uri(uri)
    priced = price_batch(body) if batch else [price_request(http_method, uri)]
    units = sum(p.units for p in priced)
    user_key = user.strip().lower() if user else None
    reservation = _counter.submit(user_key, units) if user_key else None
    fields = (
        f"user={_token(user_key)} tool={_token(get_current_tool_name())} "
        f"method={_token(_method_label(priced, batch))} parts={len(priced)} units={units}"
    )
    limit = _lenient(get_gmail_user_units_per_minute, DEFAULT_USER_UNITS_PER_MINUTE)
    return _Metered(user_key, batch, priced, units, reservation, fields, limit)


def _tail(metered: _Metered) -> str:
    minute_units = metered.reservation.result() if metered.reservation else None
    return f"minute_units={_token(minute_units)} limit={metered.limit}"


def _log_response(metered: _Metered, response: Any, content: Any) -> None:
    status = int(getattr(response, "status", 0) or 0)
    outcomes: Optional[list[PartOutcome]] = None
    if metered.batch and status < 300:
        content_type = (
            response.get("content-type") if hasattr(response, "get") else None
        )
        outcomes = parse_batch_response(content_type, content)
    if outcomes is not None:
        rejected = [o for o in outcomes if o.status >= 400]
        reasons = Counter(o.reason or str(o.status) for o in rejected)
        reason = reasons.most_common(1)[0][0] if reasons else None
        rejected_parts: Any = len(rejected)
    elif metered.batch and status < 300:
        reason, rejected_parts = None, "-"
    else:
        reason = error_reason(content) if status >= 400 else None
        rejected_parts = len(metered.priced) if status >= 400 else 0

    logger.info(
        f"{LOG_PREFIX} {metered.fields} status={status} reason={_token(reason)} "
        f"rejected_parts={rejected_parts} {_tail(metered)}"
    )
    if outcomes and rejected_parts:
        statuses = Counter(str(o.status) for o in outcomes)
        part_reasons = Counter(o.reason or "-" for o in outcomes if o.status >= 400)
        logger.info(
            f"{PARTS_LOG_PREFIX} user={_token(metered.user_key)} "
            f"tool={_token(get_current_tool_name())} parts={len(outcomes)} "
            "statuses="
            + ",".join(f"{k}:{v}" for k, v in sorted(statuses.items()))
            + " reasons="
            + ",".join(f"{_token(k)}:{v}" for k, v in sorted(part_reasons.items()))
        )


def meter_gmail_request(
    send: Callable[[], tuple[Any, Any]],
    *,
    user: Optional[str],
    http_method: str,
    uri: str,
    body: Any,
) -> tuple[Any, Any]:
    """Count, send and log one Gmail HTTP request; return ``send()``'s result.

    Fails open: a fault in pricing, counting, parsing or logging is logged and
    never changes or blocks the request.
    """
    if not _lenient(is_gmail_quota_meter_enabled, DEFAULT_METER_ENABLED):
        return send()
    try:
        metered = _prepare(user, http_method, uri, body)
    except Exception as exc:
        _warn_meter_fault("pricing", exc)
        return send()

    try:
        response, content = send()
    except Exception as exc:
        try:
            logger.info(
                f"{LOG_PREFIX} {metered.fields} status=error "
                f"reason={_token(type(exc).__name__)} rejected_parts=- "
                f"{_tail(metered)}"
            )
        except Exception as log_exc:
            _warn_meter_fault("logging", log_exc)
        raise

    try:
        _log_response(metered, response, content)
    except Exception as exc:
        _warn_meter_fault("reading the response", exc)
    return response, content

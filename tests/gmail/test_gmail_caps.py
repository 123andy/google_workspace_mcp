"""Per-call Gmail caps: over a cap, clamp and say how to fetch the rest."""

from typing import Any
from unittest.mock import Mock

import pytest

import gmail.gmail_limits as limits
from gmail.gmail_limits import clamp_ids
from gmail.gmail_tools import (
    batch_modify_gmail_message_labels,
    get_gmail_messages_content_batch,
    get_gmail_threads_content_batch,
    search_gmail_messages,
)
from tests.gmail.test_search_gmail_messages_headers import (
    _build_service,
    _get_call_kwargs,
    _list_response,
    _metadata_response,
)

USER = "user@example.com"
_ENVS = (
    limits.SEARCH_MAX_PAGE_SIZE_ENV,
    limits.SEARCH_MAX_HEADERS_ENV,
    limits.MESSAGES_BATCH_MAX_IDS_ENV,
    limits.THREADS_BATCH_MAX_IDS_ENV,
    limits.VERIFY_LABEL_CHANGES_ENV,
)


def _unwrap(tool: Any) -> Any:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture(autouse=True)
def _default_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENVS:
        monkeypatch.delenv(name, raising=False)


class _FakeBatch:
    def __init__(self, callback: Any, added: list[str]) -> None:
        self._callback = callback
        self._requests: list[tuple[str, Any]] = []
        self._added = added

    def add(self, request: Any, request_id: str) -> None:
        self._requests.append((request_id, request))
        self._added.append(request_id)

    def execute(self) -> None:
        for request_id, request in self._requests:
            self._callback(request_id, request.execute(), None)


def test_defaults_zero_and_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    assert limits.get_gmail_search_max_page_size() == 25
    assert limits.get_gmail_search_max_headers() == 25
    assert limits.get_gmail_messages_batch_max_ids() == 25
    assert limits.get_gmail_threads_batch_max_ids() == 10
    assert limits.get_gmail_verify_label_changes_default() is True

    monkeypatch.setenv(limits.MESSAGES_BATCH_MAX_IDS_ENV, "0")
    assert limits.get_gmail_messages_batch_max_ids() is None
    monkeypatch.setenv(limits.THREADS_BATCH_MAX_IDS_ENV, "-1")
    with pytest.raises(ValueError, match=limits.THREADS_BATCH_MAX_IDS_ENV):
        limits.validate_gmail_limits()
    monkeypatch.delenv(limits.THREADS_BATCH_MAX_IDS_ENV)
    monkeypatch.setenv(limits.VERIFY_LABEL_CHANGES_ENV, "sometimes")
    with pytest.raises(ValueError, match=limits.VERIFY_LABEL_CHANGES_ENV):
        limits.validate_gmail_limits()


def test_clamp_ids() -> None:
    assert clamp_ids(["a", "b", "c"], 2) == (["a", "b"], ["c"])
    assert clamp_ids(["a"], 2) == (["a"], [])
    assert clamp_ids(["a", "b"], None) == (["a", "b"], [])


async def _search(service: Any, **kwargs: Any) -> str:
    return await _unwrap(search_gmail_messages)(
        service=service, query="q", user_google_email=USER, **kwargs
    )


def _list_kwargs(service: Any) -> dict[str, Any]:
    return service.users.return_value.messages.return_value.list.call_args.kwargs


@pytest.mark.asyncio
async def test_search_page_size_over_cap_is_clamped_and_noted() -> None:
    service = _build_service(list_response=_list_response(["m1"], "next-token"))

    result = await _search(service, page_size=100)

    assert _list_kwargs(service)["maxResults"] == 25
    assert "page_size 100 is above this server's limit of 25" in result
    assert "next_page_token" in result


@pytest.mark.asyncio
async def test_search_within_cap_is_unchanged() -> None:
    service = _build_service(list_response=_list_response(["m1"]))

    result = await _search(service, page_size=10)

    assert _list_kwargs(service)["maxResults"] == 10
    assert "Note:" not in result


@pytest.mark.asyncio
async def test_search_cap_zero_removes_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(limits.SEARCH_MAX_PAGE_SIZE_ENV, "0")
    service = _build_service(list_response=_list_response(["m1"]))

    await _search(service, page_size=100)

    assert _list_kwargs(service)["maxResults"] == 100


@pytest.mark.asyncio
async def test_search_headers_over_cap_fetch_only_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(limits.SEARCH_MAX_HEADERS_ENV, "2")
    ids = ["m1", "m2", "m3"]
    service = _build_service(
        list_response=_list_response(ids),
        message_responses={(mid, "metadata"): _metadata_response(mid) for mid in ids},
    )

    result = await _search(service, include_headers=True)

    assert [call["id"] for call in _get_call_kwargs(service)] == ["m1", "m2"]
    assert "Headers: not fetched (over the header limit)" in result
    assert "headers were fetched for the first 2 results only" in result
    assert 'message_ids=["m3"]' in result


@pytest.mark.asyncio
async def test_messages_batch_over_cap_fetches_cap_and_lists_the_rest() -> None:
    ids = [f"m{i}" for i in range(30)]
    added: list[str] = []
    service = Mock()
    service.users().messages().get.side_effect = lambda **kw: Mock(
        execute=Mock(return_value={"id": kw["id"], "payload": {"headers": []}})
    )
    service.new_batch_http_request.side_effect = lambda callback: _FakeBatch(
        callback, added
    )

    result = await _unwrap(get_gmail_messages_content_batch)(
        service=service, message_ids=ids, user_google_email=USER, format="metadata"
    )

    assert added == ids[:25]
    assert result.startswith("Retrieved 25 messages")
    assert "30 message IDs were requested" in result
    assert '"m25", "m26", "m27", "m28", "m29"' in result
    assert '"m24"' not in result.split("Note:")[1]


@pytest.mark.asyncio
async def test_threads_batch_over_cap_fetches_cap_and_lists_the_rest() -> None:
    ids = [f"t{i}" for i in range(12)]
    added: list[str] = []
    service = Mock()
    service.users().threads().get.side_effect = lambda **kw: Mock(
        execute=Mock(return_value={"id": kw["id"], "messages": []})
    )
    service.new_batch_http_request.side_effect = lambda callback: _FakeBatch(
        callback, added
    )

    result = await _unwrap(get_gmail_threads_content_batch)(
        service=service, thread_ids=ids, user_google_email=USER
    )

    assert added == ids[:10]
    assert "12 thread IDs were requested" in result
    assert 'thread_ids set to the remaining 2: ["t10", "t11"]' in result


def _label_service() -> Mock:
    service = Mock()
    service.users().messages().get.side_effect = lambda **kw: Mock(
        execute=Mock(return_value={"id": kw["id"], "labelIds": ["TRASH"]})
    )
    service.new_batch_http_request.side_effect = lambda callback: _FakeBatch(
        callback, []
    )
    return service


async def _modify(service: Mock, **kwargs: Any) -> str:
    return await _unwrap(batch_modify_gmail_message_labels)(
        service=service,
        user_google_email=USER,
        message_ids=["m1"],
        add_label_ids=["TRASH"],
        **kwargs,
    )


def _read_backs(service: Mock) -> int:
    return service.users.return_value.messages.return_value.get.call_count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "verify", "verified"),
    [
        (None, None, True),
        ("false", None, False),
        ("false", True, True),
        ("true", False, False),
    ],
)
async def test_verify_default_comes_from_env_and_explicit_values_win(
    monkeypatch: pytest.MonkeyPatch,
    env: Any,
    verify: Any,
    verified: bool,
) -> None:
    if env is not None:
        monkeypatch.setenv(limits.VERIFY_LABEL_CHANGES_ENV, env)
    service = _label_service()
    kwargs = {} if verify is None else {"verify": verify}

    result = await _modify(service, **kwargs)

    assert ("NOT VERIFIED" in result) is not verified
    assert (_read_backs(service) > 0) is verified

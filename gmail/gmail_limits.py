"""Env-configured caps on how much Gmail one tool call may fetch.

Every Gmail read spends the user's per-minute quota units (see
``core.gmail_quota``), so these bound the cost of a single call. A request
over a cap is not an error: the tool clamps it and says in its output how to
fetch the rest. ``0`` removes a cap; anything but a non-negative integer
raises, and the server checks every setting at startup.

- ``WORKSPACE_MCP_GMAIL_SEARCH_MAX_PAGE_SIZE`` (25): results per
  ``search_gmail_messages`` page.
- ``WORKSPACE_MCP_GMAIL_SEARCH_MAX_HEADERS`` (25): results whose headers
  ``search_gmail_messages(include_headers=True)`` fetches.
- ``WORKSPACE_MCP_GMAIL_MESSAGES_BATCH_MAX_IDS`` (25): IDs per
  ``get_gmail_messages_content_batch`` call.
- ``WORKSPACE_MCP_GMAIL_THREADS_BATCH_MAX_IDS`` (10): IDs per
  ``get_gmail_threads_content_batch`` call.
- ``WORKSPACE_MCP_GMAIL_VERIFY_LABEL_CHANGES`` (true): whether
  ``batch_modify_gmail_message_labels`` reads messages back when the caller
  does not pass ``verify``.
"""

from __future__ import annotations

import os
from typing import Optional, Sequence

SEARCH_MAX_PAGE_SIZE_ENV = "WORKSPACE_MCP_GMAIL_SEARCH_MAX_PAGE_SIZE"
SEARCH_MAX_HEADERS_ENV = "WORKSPACE_MCP_GMAIL_SEARCH_MAX_HEADERS"
MESSAGES_BATCH_MAX_IDS_ENV = "WORKSPACE_MCP_GMAIL_MESSAGES_BATCH_MAX_IDS"
THREADS_BATCH_MAX_IDS_ENV = "WORKSPACE_MCP_GMAIL_THREADS_BATCH_MAX_IDS"
VERIFY_LABEL_CHANGES_ENV = "WORKSPACE_MCP_GMAIL_VERIFY_LABEL_CHANGES"

DEFAULT_SEARCH_MAX_PAGE_SIZE = 25
DEFAULT_SEARCH_MAX_HEADERS = 25
DEFAULT_MESSAGES_BATCH_MAX_IDS = 25
DEFAULT_THREADS_BATCH_MAX_IDS = 10
DEFAULT_VERIFY_LABEL_CHANGES = True


def _cap(env_name: str, default: int) -> Optional[int]:
    """Unset → ``default``; ``0`` → no cap (None); positive int → that cap."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        raise ValueError(f"{env_name} must be a non-negative integer, got {raw!r}")
    return value or None


def get_gmail_search_max_page_size() -> Optional[int]:
    return _cap(SEARCH_MAX_PAGE_SIZE_ENV, DEFAULT_SEARCH_MAX_PAGE_SIZE)


def get_gmail_search_max_headers() -> Optional[int]:
    return _cap(SEARCH_MAX_HEADERS_ENV, DEFAULT_SEARCH_MAX_HEADERS)


def get_gmail_messages_batch_max_ids() -> Optional[int]:
    return _cap(MESSAGES_BATCH_MAX_IDS_ENV, DEFAULT_MESSAGES_BATCH_MAX_IDS)


def get_gmail_threads_batch_max_ids() -> Optional[int]:
    return _cap(THREADS_BATCH_MAX_IDS_ENV, DEFAULT_THREADS_BATCH_MAX_IDS)


def get_gmail_verify_label_changes_default() -> bool:
    raw = os.getenv(VERIFY_LABEL_CHANGES_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_VERIFY_LABEL_CHANGES
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{VERIFY_LABEL_CHANGES_ENV} must be true or false, got {raw!r}")


def validate_gmail_limits() -> None:
    """Raise on any invalid setting, so a bad deployment fails at startup."""
    get_gmail_search_max_page_size()
    get_gmail_search_max_headers()
    get_gmail_messages_batch_max_ids()
    get_gmail_threads_batch_max_ids()
    get_gmail_verify_label_changes_default()


def clamp_ids(ids: Sequence[str], cap: Optional[int]) -> tuple[list[str], list[str]]:
    """Split ``ids`` into the first ``cap`` and the rest (no cap keeps all)."""
    ids = list(ids)
    if cap is None or len(ids) <= cap:
        return ids, []
    return ids[:cap], ids[cap:]


def ids_over_cap_note(
    *, tool: str, param: str, kind: str, cap: int, remaining: Sequence[str]
) -> str:
    """Tell the caller a list was clamped and how to fetch the rest."""
    total = cap + len(remaining)
    quoted = ", ".join(f'"{item}"' for item in remaining)
    return (
        f"Note: {total} {kind} IDs were requested, but this server returns at most "
        f"{cap} per call, so only the first {cap} are included. To fetch the rest, "
        f"call {tool} again with {param} set to the remaining {len(remaining)}: "
        f"[{quoted}]"
    )


def search_page_size_note(requested: int, cap: int, has_more: bool) -> str:
    more = (
        "Pass next_page_token as page_token to fetch the next page."
        if has_more
        else "There are no further results."
    )
    return (
        f"Note: page_size {requested} is above this server's limit of {cap}, so at "
        f"most {cap} results were returned. {more}"
    )


def search_headers_note(cap: int, remaining: Sequence[str]) -> str:
    quoted = ", ".join(f'"{item}"' for item in remaining)
    return (
        f"Note: headers were fetched for the first {cap} results only (this "
        f"server's limit). For the other {len(remaining)}, call "
        f"get_gmail_messages_content_batch with format='metadata' and "
        f"message_ids=[{quoted}]."
    )

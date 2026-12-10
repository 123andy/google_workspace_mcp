"""
The retirement redirect: mode-dependent answers, the shared wording and the rules for
a "moved to Scientist Pages" link.

The wording lives in ``artifacts_migration.txt`` so it can change without touching code.
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Optional, TypeVar
from urllib.parse import urlsplit

from gartifacts.artifacts_config import moved_hosts, redirect_mode

_WORDING_FILE = Path(__file__).with_name("artifacts_migration.txt")
_SECTION = re.compile(r"^\[([a-z_]+)\]\s*$")

# A Scientist Pages page ID: 6 letters or digits, or the older 22 URL-safe characters.
_PAGE_ID = re.compile(r"[A-Za-z0-9]{6}|[A-Za-z0-9_-]{22}", re.ASCII)

F = TypeVar("F", bound=Callable)


class MovedLinkError(ValueError):
    """The forwarding link is not acceptable; the message is safe to show."""


@lru_cache(maxsize=1)
def wording() -> Dict[str, str]:
    """The sections of the wording file, by name."""
    sections: Dict[str, list] = {}
    current: Optional[str] = None
    for line in _WORDING_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            continue
        match = _SECTION.match(line)
        if match:
            current = match.group(1)
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def redirect_active() -> bool:
    """True in soft and hard modes."""
    return redirect_mode() != "off"


def with_user_line(text: str) -> str:
    """Append the say-this-to-the-user line in soft and hard modes only."""
    if not redirect_active():
        return text
    return f"{text}\n\n{wording()['user_line']}"


def with_tool_suffix(fn: F) -> F:
    """Add the use-Scientist-Pages sentence to a tool's description in soft and hard.

    Applied innermost, at import time, so in ``off`` mode the tool is untouched.
    """
    if redirect_active() and fn.__doc__:
        # Right after the summary paragraph: the Google-service decorator rewrites the
        # docstring and can drop what follows the Args section.
        head, sep, rest = fn.__doc__.partition("\n\n")
        fn.__doc__ = f"{head}\n\n    {wording()['tool_suffix']}{sep}{rest}"
    return fn


def register_refusal(legacy_publish: bool) -> Optional[str]:
    """The answer that replaces registration, or None when registering may go ahead."""
    mode = redirect_mode()
    if mode == "hard":
        return with_user_line(wording()["hard_refusal"])
    if mode == "soft" and not legacy_publish:
        return with_user_line(wording()["soft_refusal"])
    return None


def after_registration(text: str) -> str:
    """Add the retirement notice to a legacy registration answer in soft mode."""
    if redirect_mode() != "soft":
        return text
    return with_user_line(f"{text}\n\n{wording()['legacy_notice']}")


def validate_moved_url(raw: str) -> str:
    """Return ``raw`` if it is an https page link on an allowed host, else raise."""
    value = raw or ""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise MovedLinkError("That is not a valid link.") from exc
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise MovedLinkError("The page link must start with https://.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise MovedLinkError("The page link must not contain a user name or password.")
    if port is not None or host not in moved_hosts():
        raise MovedLinkError(
            "The page link must be on an allowed Scientist Pages host: "
            + ", ".join(moved_hosts())
            + "."
        )
    if parts.query or parts.fragment or any(c in value for c in " \\\r\n\t"):
        raise MovedLinkError("The page link must have no query, fragment or spaces.")
    segments = parts.path.split("/")
    if (
        len(segments) not in (3, 4)
        or segments[0] != ""
        or segments[1] != "p"
        or not _PAGE_ID.fullmatch(segments[2])
        or (len(segments) == 4 and segments[3] != "")
    ):
        raise MovedLinkError(
            "The page link must look like https://<host>/p/<page id> "
            "(6 or 22 characters, letters, digits, - and _)."
        )
    return f"https://{host}/p/{segments[2]}"

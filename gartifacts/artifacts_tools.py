"""
Artifact tools (opt-in).

``register_artifact`` publishes a bundle folder the caller owns; ``get_artifact_policy``
tells a packaging skill which hosts and limits the server enforces. Neither is loaded
unless the artifacts service is selected or WORKSPACE_MCP_ARTIFACTS is set.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from urllib.parse import urlsplit

from mcp.types import ToolAnnotations

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gartifacts.artifacts_config import viewer_base_url
from gartifacts.artifacts_drive import ArtifactError, get_folder
from gartifacts.artifacts_helpers import (
    format_policy,
    format_registration,
    register_bundle,
)
from gartifacts.artifacts_links import build_link_segment, parse_link_segment
from gartifacts.artifacts_policy import PolicyError, load_policy, policy_version
from gartifacts.artifacts_redirect import (
    MovedLinkError,
    after_registration,
    redirect_active,
    register_refusal,
    validate_moved_url,
    wording,
    with_tool_suffix,
    with_user_line,
)
from gartifacts.artifacts_registry import get_artifact_registry

logger = logging.getLogger(__name__)


@server.tool(
    title="Register Artifact",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@handle_http_errors("register_artifact", service_type="drive")
@require_google_service("drive", "drive_read")
@with_tool_suffix
async def register_artifact(
    service, user_google_email: str, folder_id: str, legacy_publish: bool = False
) -> str:
    """
    Publishes an artifact bundle so the artifact viewer will serve it.

    The folder must be owned by you and sit at Claude/Artifacts/<bundle> in your My
    Drive, with an index.html at its top level. The bundle's files are checked against
    the content policy and any problems are returned as warnings. Registering the same
    folder again is safe and returns the same link.

    Args:
        user_google_email (str): The user's Google email address. Required.
        folder_id (str): The ID of the bundle folder. Required.

    Returns:
        str: The viewer link and any policy warnings.
    """
    logger.info("[register_artifact] Invoked. Email: '%s'", user_google_email)
    refusal = register_refusal(legacy_publish)
    if refusal is not None:
        return refusal
    try:
        policy = load_policy()
        result = await register_bundle(
            service,
            user_google_email,
            folder_id,
            get_artifact_registry(),
            policy,
            viewer_base_url(),
        )
    except (ArtifactError, PolicyError) as exc:
        raise UserInputError(str(exc)) from exc
    return after_registration(format_registration(result, policy_version(policy)))


@server.tool(
    title="Get Artifact Policy",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@with_tool_suffix
async def get_artifact_policy() -> str:
    """
    Returns the content policy the artifact viewer enforces.

    Call this before building an artifact to learn which hosts it may load libraries,
    styles, fonts and images from, the size limits, what the sandbox forbids, and a
    short rules block to follow. The policy_version changes whenever the policy does.

    Returns:
        str: The policy as JSON.
    """
    try:
        described = format_policy(load_policy())
    except PolicyError as exc:
        raise UserInputError(str(exc)) from exc
    if not redirect_active():
        return described
    # Keep the answer valid JSON: the notice is one more key at the end.
    notice = wording()["user_line"].removeprefix("Tell the user in your reply: ")
    return json.dumps({**json.loads(described), "say_to_user": notice}, indent=2)


_MAX_LISTED = 50
_DRIVE_CHECKS_AT_ONCE = 8


async def _folder_state(service, folder_id: str) -> str:
    """ "present", "missing" or "unknown" for a bundle's Drive folder."""
    try:
        meta = await get_folder(service, folder_id)
    except Exception as exc:  # noqa: BLE001 - classify by status, never fail the list
        status = getattr(getattr(exc, "resp", None), "status", None)
        return "missing" if status == 404 else "unknown"
    return "missing" if meta.get("trashed") else "present"


@server.tool(
    title="List My Artifacts",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@handle_http_errors("list_my_artifacts", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def list_my_artifacts(service, user_google_email: str) -> str:
    """
    Lists the artifacts you have published, with steps to move them to Scientist Pages.

    Read-only. It cannot move anything itself.

    Args:
        user_google_email (str): The user's Google email address. Required.

    Returns:
        str: Your artifacts, a retirement notice and the migration steps.
    """
    logger.info("[list_my_artifacts] Invoked. Email: '%s'", user_google_email)
    records = await asyncio.to_thread(
        get_artifact_registry().list_by_owner, user_google_email
    )
    shown = records[:_MAX_LISTED]
    gate = asyncio.Semaphore(_DRIVE_CHECKS_AT_ONCE)

    async def check(record):
        async with gate:
            return await _folder_state(service, record.folder_id)

    states = await asyncio.gather(*(check(r) for r in shown))
    base = viewer_base_url()
    lines = [wording()["retirement_notice"], ""]
    if not records:
        lines.append("You have no registered artifacts.")
    else:
        lines.append(f"Your artifacts ({len(records)}):")
    for record, state in zip(shown, states):
        link = (
            f"{base}/a/{build_link_segment(record.hash, record.slug)}/"
            if base
            else f"/a/{build_link_segment(record.hash, record.slug)}/"
        )
        when = datetime.fromtimestamp(record.registered_at, timezone.utc)
        lines.append(
            f"- {record.title}: {link} | Drive folder {record.folder_id} ({state}) | "
            f"registered {when:%Y-%m-%d}"
            + (f" | moved to {record.moved_to}" if record.moved_to else "")
        )
    if len(records) > len(shown):
        lines.append(f"(Showing the newest {len(shown)}.)")
    lines += ["", wording()["steps"]]
    return with_user_line("\n".join(lines))


@server.tool(
    title="Mark Artifact Moved",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@handle_http_errors("mark_artifact_moved", service_type="drive")
@require_google_service("drive", "drive_read")
async def mark_artifact_moved(
    service, user_google_email: str, artifact: str, pages_url: str = ""
) -> str:
    """
    Makes the old artifact link forward to its new Scientist Pages page. Owner only.

    Args:
        user_google_email (str): The user's Google email address. Required.
        artifact (str): The artifact's viewer link, or its <hash>-<slug> part.
        pages_url (str): The new page link, https://scientistpages.com/p/<id>.
            Leave empty to clear the forwarding.

    Returns:
        str: What was set or cleared.
    """
    logger.info("[mark_artifact_moved] Invoked. Email: '%s'", user_google_email)
    path = urlsplit(artifact.strip()).path if "://" in artifact else artifact.strip()
    segment = path.split("/a/", 1)[1] if "/a/" in path else path
    artifact_hash = parse_link_segment(segment.strip("/").split("/", 1)[0])
    if not artifact_hash:
        raise UserInputError("That is not an artifact link.")
    target = None
    if pages_url.strip():
        try:
            target = validate_moved_url(pages_url.strip())
        except MovedLinkError as exc:
            raise UserInputError(str(exc)) from exc
    record = await asyncio.to_thread(
        get_artifact_registry().set_moved, artifact_hash, user_google_email, target
    )
    if record is None:
        raise UserInputError("No artifact of yours has that link.")
    text = (
        f"'{record.title}' now forwards to {target}."
        if target
        else f"'{record.title}' no longer forwards; its old link shows the artifact."
    )
    return with_user_line(text)

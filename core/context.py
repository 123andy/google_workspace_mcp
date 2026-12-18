# core/context.py
import contextvars
from typing import Optional

# Context variable to hold injected credentials for the life of a single request.
_injected_oauth_credentials = contextvars.ContextVar(
    "injected_oauth_credentials", default=None
)

# Context variable to hold FastMCP session ID for the life of a single request.
_fastmcp_session_id = contextvars.ContextVar("fastmcp_session_id", default=None)


def get_injected_oauth_credentials():
    """
    Retrieve injected OAuth credentials for the current request context.
    This is called by the authentication layer to check for request-scoped credentials.
    """
    return _injected_oauth_credentials.get()


def set_injected_oauth_credentials(credentials: Optional[dict]):
    """
    Set or clear the injected OAuth credentials for the current request context.
    This is called by the service decorator.
    """
    _injected_oauth_credentials.set(credentials)


def get_fastmcp_session_id() -> Optional[str]:
    """
    Retrieve the FastMCP session ID for the current request context.
    This is called by authentication layer to get the current session.
    """
    return _fastmcp_session_id.get()


def set_fastmcp_session_id(session_id: Optional[str]):
    """
    Set or clear the FastMCP session ID for the current request context.
    This is called when a FastMCP request starts.
    """
    _fastmcp_session_id.set(session_id)


# Name of the MCP tool whose code is running, so the Gmail quota meter can
# attribute each Google request to it. asyncio.to_thread copies the context,
# so worker threads see the value set by the service decorator.
_current_tool_name: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "current_tool_name", default=None
)


def get_current_tool_name() -> Optional[str]:
    """Return the name of the tool running in this context, if any."""
    return _current_tool_name.get()


def set_current_tool_name(tool_name: Optional[str]) -> contextvars.Token:
    """Set the running tool's name; pass the token to reset_current_tool_name."""
    return _current_tool_name.set(tool_name)


def reset_current_tool_name(token: contextvars.Token) -> None:
    """Restore the tool name that was current before set_current_tool_name."""
    _current_tool_name.reset(token)

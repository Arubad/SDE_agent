"""Scopes for the own MCP servers (A3, P4, P5).

Every tool of every own server needs exactly one scope. A token is issued for one server URL (its `resource`,
RFC 8707); every grant holds that server's base scope (`SERVER_SCOPE`), whatever else it asked for.
"""
from __future__ import annotations

from urllib.parse import urlsplit

SCOPES = ("kb:read", "learner:read", "learner:write", "ingest:write", "web:read")

SERVER_SCOPE = {"knowledge": "kb:read", "learner": "learner:read", "ingestion": "kb:read", "web": "web:read"}

TOOL_SCOPES: dict[str, dict[str, str]] = {
    "knowledge": {"list_roadmaps": "kb:read", "search": "kb:read", "get_section": "kb:read",
                  "list_resources": "kb:read"},
    "learner": {"recall": "learner:read", "list_facts": "learner:read", "get_progress": "learner:read",
                "remember": "learner:write", "forget": "learner:write", "set_mastery": "learner:write"},
    "ingestion": {"create_roadmap": "ingest:write", "approve_roadmap": "ingest:write",
                  "ingestion_status": "kb:read", "wait_for_ingestion": "kb:read", "ingestion_report": "kb:read"},
    "web": {"search": "web:read", "fetch": "web:read"},
}


def resource_url(base: str, server: str) -> str:
    """The MCP server URL a token is bound to. `base` is `PUBLIC_BASE_URL` (no trailing `/`)."""
    return f"{base}/mcp/{server}"


def _canonical(url: str) -> str | None:
    """`scheme://host[:port]/path` with the scheme and host lowercased and one trailing `/` dropped; None for
    anything with a query or fragment, or that does not parse."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc or parts.query or parts.fragment or "?" in url or "#" in url:
        return None
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


def server_for_resource(base: str, resource: str) -> str | None:
    """The own server `resource` names, else None. The scheme and host compare case-insensitively, the path
    exactly (one trailing `/` tolerated)."""
    wanted = _canonical(resource)
    if wanted is None:
        return None
    for server in SERVER_SCOPE:
        if wanted == _canonical(resource_url(base.rstrip("/"), server)):
            return server
    return None

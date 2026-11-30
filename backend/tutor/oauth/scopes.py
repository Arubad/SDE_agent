"""Scopes for the own MCP servers (A3, P4, P5).

Every tool of every own server needs exactly one scope. A token is issued for one server URL (its `resource`,
RFC 8707); a client that asks for no scope gets that server's base scope (`SERVER_SCOPE`).
"""
from __future__ import annotations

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


def server_for_resource(base: str, resource: str) -> str | None:
    """The own server `resource` names (a trailing `/` is ignored), else None."""
    wanted = (resource or "").rstrip("/")
    for server in SERVER_SCOPE:
        if wanted == resource_url(base.rstrip("/"), server):
            return server
    return None

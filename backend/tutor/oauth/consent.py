"""The consent page (A3): plain HTML from f-strings, every interpolated value escaped with `html.escape`.

The page is served with headers that keep it out of frames and caches. Its CSP `form-action` lists the client's
redirect origin next to `'self'`: browsers apply `form-action` to the redirects that follow a form submission, and
the consent form ends in a 302 to that redirect URI.
"""
from __future__ import annotations

import re
from html import escape
from urllib.parse import urlsplit

from starlette.responses import HTMLResponse, RedirectResponse

from mcp.server.auth.provider import construct_redirect_uri

EXPIRED = "This sign-in link expired. Start again from your MCP client."
WRONG_PASSCODE = "Wrong passcode"
CHOOSE = "Choose Allow or Deny. Start again from your MCP client."

SCOPE_TEXT = {
    "kb:read": "Read your roadmaps and the knowledge base built from them",
    "learner:read": "Read what the tutor remembers about you and your progress",
    "learner:write": "Change what the tutor remembers about you and your mastery",
    "ingest:write": "Create and approve new roadmaps",
    "web:read": "Search the web and read pages through the tutor",
}
SERVER_TEXT = {
    "knowledge": "your roadmaps and their sources",
    "learner": "what the tutor remembers about you",
    "ingestion": "adding new roadmaps",
    "web": "web search and page reading",
}

# Schemes a form must never be sent to, even by way of a redirect.
UNSAFE_SCHEMES = {"javascript", "data", "vbscript", "file", "blob", "filesystem", "about"}
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(:[0-9]{1,5})?")

_STYLE = """
:root { color-scheme: light dark; --bg: #f6f7f9; --fg: #1d2330; --muted: #5b6475; --card: #ffffff;
        --line: #dde1e8; --accent: #2f5bd3; --error: #b42318; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #12151b; --fg: #e6e9ef; --muted: #9aa3b2; --card: #1b2029; --line: #2c3340; --accent: #7d9bff;
          --error: #ff8a80; }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.5 system-ui, sans-serif; }
main { max-width: 32rem; margin: 3rem auto; padding: 0 1rem; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 1.5rem; }
.stack > * + * { margin-top: 1rem; }
.page-title { font-size: 1.35rem; margin: 0; }
.muted { color: var(--muted); }
.small { font-size: 0.875rem; }
.error { color: var(--error); font-weight: 600; }
ul { margin: 0.25rem 0 0; padding-left: 1.25rem; }
label { display: block; font-weight: 600; }
input[type=password] { display: block; width: 100%; margin-top: 0.35rem; padding: 0.55rem 0.7rem; font: inherit;
  color: inherit; background: transparent; border: 1px solid var(--line); border-radius: 8px; }
.actions { display: flex; gap: 0.75rem; }
button { font: inherit; padding: 0.55rem 1.2rem; border-radius: 8px; border: 1px solid var(--accent);
  background: var(--accent); color: #fff; cursor: pointer; }
button.secondary { background: transparent; color: var(--fg); border-color: var(--line); }
"""


def redirect_source(redirect_uri: str) -> str | None:
    """The CSP source for a redirect URI: `scheme://host[:port]` for http(s), `scheme:` for an app's own scheme;
    None when it cannot be written safely into the header."""
    try:
        parts = urlsplit(redirect_uri)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if not _SCHEME.fullmatch(scheme) or scheme in UNSAFE_SCHEMES:
        return None
    if scheme not in ("http", "https"):
        return f"{scheme}:"
    host = parts.netloc.rsplit("@", 1)[-1].lower()
    return f"{scheme}://{host}" if _HOST.fullmatch(host) else None


def security_headers(redirect_uri: str | None = None) -> dict[str, str]:
    form_action = "'self'"
    source = redirect_source(redirect_uri) if redirect_uri else None
    if source:
        form_action += f" {source}"
    return {
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": (f"default-src 'none'; style-src 'unsafe-inline'; form-action {form_action}; "
                                    "frame-ancestors 'none'"),
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def _document(title: str, body: str) -> str:
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
            f'<body><main class="card stack">{body}</main></body></html>')


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or url
    except ValueError:
        return url


def consent_page(request_id: str, client_id: str, client_name: str | None, server: str, scopes: list[str],
                 redirect_uri: str, *, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    host = _host(client_id)
    name = client_name or host
    items = "".join(f"<li>{escape(SCOPE_TEXT.get(s, s))} <span class=\"muted small\">({escape(s)})</span></li>"
                    for s in scopes)
    alert = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    body = (
        f'<h1 class="page-title">Allow {escape(name)} to use your tutor?</h1>'
        f"<p><strong>{escape(name)}</strong> from <strong>{escape(host)}</strong> wants to connect to your tutor's "
        f"<strong>{escape(server)}</strong> server ({escape(SERVER_TEXT.get(server, server))}).</p>"
        f"<div><p class=\"muted small\">If you allow it, it can:</p><ul>{items}</ul></div>"
        f"{alert}"
        f'<form method="post" action="/oauth/consent" class="stack">'
        f'<input type="hidden" name="request" value="{escape(request_id)}">'
        f'<label for="passcode">Your passcode'
        f'<input type="password" id="passcode" name="passcode" autocomplete="current-password" autofocus></label>'
        f'<div class="actions"><button type="submit" name="decision" value="allow">Allow</button>'
        f'<button type="submit" class="secondary" name="decision" value="deny">Deny</button></div>'
        f"</form>"
        f'<p class="muted small">Only allow apps you trust. You can take this access back later in Settings.</p>'
    )
    return HTMLResponse(_document("Allow access?", body), status_code=status_code,
                        headers=security_headers(redirect_uri))


def message_page(message: str, status_code: int) -> HTMLResponse:
    body = f'<h1 class="page-title">Roadmap Tutor</h1><p class="error" role="alert">{escape(message)}</p>'
    return HTMLResponse(_document("Roadmap Tutor", body), status_code=status_code, headers=security_headers())


def redirect_to_client(redirect_uri: str, **params: str | None) -> RedirectResponse:
    """302 to the client's validated redirect URI with `params` (None values left out) added to its query."""
    return RedirectResponse(construct_redirect_uri(redirect_uri, **params), status_code=302,
                            headers=security_headers(redirect_uri))

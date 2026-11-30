"""Serve the own MCP servers in the API under /mcp/<name>/ (Streamable HTTP, stateful), behind McpGuard.

The servers depend on the engine, net and index that exist only inside the API's lifespan, while mounts must be
registered when the app is created. So `mount_mcp` registers, per name, a thin dispatcher that looks the server's
HTTP app up in `app.state.mcp_http` at request time (503 until startup has finished), and returns `serve`, the
context manager the lifespan enters once the servers are built: it creates each server's HTTP app, runs its
lifespan (the session manager) for as long as the API runs and publishes it in `app.state.mcp_http` (and the
servers in `app.state.mcp_servers`). Serve instances of their own: never the gateway's inproc ones (another loop).

In public mode each endpoint takes only an OAuth access token issued for its own URL (A3, P5, P6), and checks the
scope of every tool a `tools/call` names before the server sees the request (see McpGuard).
"""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

import anyio
from fastapi import FastAPI
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.tutor.oauth import store
from backend.tutor.oauth.scopes import SERVER_SCOPE, TOOL_SCOPES, resource_url

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# host[:port], where host is a bracketed IPv6 literal or a plain name / IPv4 address; anything else is refused
_HOST = re.compile(r"^(?:\[(?P<v6>[0-9a-fA-F:.]+)\]|(?P<name>[A-Za-z0-9._-]+))(?::[0-9]{1,5})?$")

MAX_BODY = 1024 * 1024  # a public-mode request body is read (to check tool scopes) up to this size, else 413

LockoutKey = Callable[[Request], str]
Verify = Callable[[str], Awaitable[dict | None]]
Serve = Callable[[Mapping[str, FastMCP]], AbstractAsyncContextManager[None]]


def host_name(value: str | None) -> str | None:
    """The hostname of a Host header, lowercased and without the port; None when it is missing or malformed."""
    m = _HOST.match((value or "").strip())
    if m is None:
        return None
    return (m.group("v6") or m.group("name")).lower()


def loopback_origin(origin: str) -> bool:
    """`http(s)://` plus a loopback host, any port, nothing else."""
    try:
        u = urlsplit(origin.strip())
        u.port  # noqa: B018  (raises on a malformed port)
    except ValueError:
        return False
    return (u.scheme.lower() in ("http", "https") and u.hostname in LOOPBACK_HOSTS and u.username is None
            and u.path in ("", "/") and not u.query and not u.fragment)


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> Response:
    return JSONResponse({"error": message}, status_code=status, headers=headers)


def metadata_url(base: str, name: str) -> str:
    """The server's protected-resource metadata document (RFC 9728: the well-known prefix before its path)."""
    return f"{base}/.well-known/oauth-protected-resource/mcp/{name}"


class _TooLarge(Exception):
    pass


async def _read_body(receive: Receive, limit: int) -> bytes | None:
    """The whole request body, or None if the client went away. Raises `_TooLarge` as soon as it passes `limit`,
    without reading further."""
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise _TooLarge()
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    """A `receive` that hands the inner app the buffered body, then the client's own messages (disconnect)."""
    pending = True

    async def replayed() -> Message:
        nonlocal pending
        if pending:
            pending = False
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replayed


def _called_tools(body: bytes) -> list[object]:
    """The `params.name` of every `tools/call` in the body (a JSON-RPC message or a batch); a missing or malformed
    name comes back as is, so it fails the scope check. A body that is not JSON names no tool: the transport parses
    it with the same `json.loads` and refuses it."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return []
    messages = payload if isinstance(payload, list) else [payload]
    names = []
    for message in messages:
        if isinstance(message, dict) and message.get("method") == "tools/call":
            params = message.get("params")
            names.append(params.get("name") if isinstance(params, dict) else None)
    return names


async def _gone(scope: Scope, receive: Receive, send: Send) -> None:
    """The refusal for a client that disconnected while its body was being read. Nobody is listening, so the status
    (nginx's 499) only keeps the app's `BaseHTTPMiddleware` layers from raising "No response returned"."""
    await Response(status_code=499)(scope, receive, send)


class McpGuard:
    """ASGI guard in front of one own MCP server (DNS rebinding and cross-site protection, plus the public-mode
    OAuth token):

    - the Host header must name a loopback host (any port), except in public mode, where the tunnel's host is
      expected and the token check applies instead;
    - an Origin header, when present, must be loopback (any port) -- in every mode;
    - in public mode (A3, P6), `Authorization: Bearer <access token>`:
      1. the token must be live (`verify`) and issued for this server's URL, else 401 `invalid_token`;
      2. it must carry the server's base scope (`SERVER_SCOPE`), else 403 `insufficient_scope`;
      3. the body of every request is read (up to 1 MiB, else 413) and replayed to the server; each `tools/call`
         in it (a single message or a batch, whatever the content type) must name a known tool (else a plain 403,
         no challenge: a typo must not send the client to re-consent) whose scope the token has (`TOOL_SCOPES`),
         else 403 `insufficient_scope`.
      Every 401 and `insufficient_scope` 403 carries a `WWW-Authenticate: Bearer` challenge with the error, a scope
      and the server's protected-resource metadata URL. A 401 names the base scope; a 403 names the token's scopes
      plus the one needed (step-up, MCP 2025-11-25), since a client re-authorizes with exactly the challenged
      scopes. The passcode is not accepted here (P6).
    Lifespan scopes pass through; websockets are refused (MCP does not use them). Nothing here logs."""

    def __init__(self, app: ASGIApp, *, public_mode: bool, lockout_key: LockoutKey, name: str | None = None,
                 verify: Verify | None = None, base_url: str | None = None):
        if public_mode and (name not in SERVER_SCOPE or verify is None or not base_url):
            raise ValueError("public mode needs the server's name, a token verifier and the public base URL")
        self.app = app
        self.public_mode = public_mode
        self.lockout_key = lockout_key  # kept for the signature: an unknown token is not a passcode guess
        self.name, self.verify = name, verify
        self.base_url = base_url.rstrip("/") if base_url else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        refusal = self._refusal(request)
        if refusal is None and self.public_mode:
            refusal, receive = await self._token_refusal(request, receive)
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refusal(self, request: Request) -> Response | None:
        headers = request.headers
        if not self.public_mode and host_name(headers.get("host")) not in LOOPBACK_HOSTS:
            return _error(403, "This MCP endpoint accepts only a loopback Host header.")
        origin = headers.get("origin")
        if origin is not None and not loopback_origin(origin):
            return _error(403, "Cross-site requests to this MCP endpoint are refused.")
        return None

    def _challenge(self, status: int, error: str, scope: str, description: str) -> Response:
        # RFC 6750 section 3.1: a request without credentials gets no error code (`error=""` means none)
        code = f'error="{error}", ' if error else ""
        header = (f'Bearer {code}scope="{scope}", '
                  f'resource_metadata="{metadata_url(self.base_url, self.name)}"')
        return JSONResponse({"error": error or "unauthorized", "error_description": description}, status_code=status,
                            headers={"WWW-Authenticate": header})

    async def _token_refusal(self, request: Request, receive: Receive) -> tuple[ASGIApp | None, Receive]:
        """Public mode: the refusal, if any, and the `receive` to pass on (replaying the body once read)."""
        base_scope = SERVER_SCOPE[self.name]
        kind, _, raw = (request.headers.get("authorization") or "").partition(" ")
        token = raw.strip() if kind.lower() == "bearer" else ""
        info = await self.verify(token) if token else None
        if info is None or info.get("resource") != resource_url(self.base_url, self.name):
            # no token at all: a bare challenge; a token that does not verify: `invalid_token`
            return self._challenge(401, "invalid_token" if token else "", base_scope,
                                   "An access token issued for this MCP server is required."), receive
        held = list(dict.fromkeys(info.get("scopes") or ()))
        scopes = set(held)

        def step_up(needed: str) -> str:
            return " ".join([*held, needed])

        if base_scope not in scopes:
            return self._challenge(403, "insufficient_scope", step_up(base_scope),
                                   f"This MCP server needs the {base_scope} scope."), receive

        declared = request.headers.get("content-length", "").strip()
        if declared.isascii() and declared.isdigit() and (len(declared) > 8 or int(declared) > MAX_BODY):
            return _error(413, "The request body is larger than 1 MiB."), receive
        try:
            body = await _read_body(receive, MAX_BODY)
        except _TooLarge:
            return _error(413, "The request body is larger than 1 MiB."), receive
        if body is None:  # the client went away: nothing to answer, nothing reaches the server
            return _gone, receive
        tools = TOOL_SCOPES[self.name]
        for tool in _called_tools(body):
            needed = tools.get(tool) if isinstance(tool, str) else None
            if needed is None:  # deny by default, but no scope would help: no challenge
                return _error(403, "unknown tool"), receive
            if needed not in scopes:
                return self._challenge(403, "insufficient_scope", step_up(needed),
                                       f"This tool needs the {needed} scope."), receive
        return None, _replay(body, receive)


class _Dispatch:
    """Forward to the server's HTTP app built in the lifespan; 503 while it does not exist (yet)."""

    def __init__(self, app: FastAPI, name: str):
        self.app, self.name = app, name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        target = (getattr(self.app.state, "mcp_http", None) or {}).get(self.name)
        if target is None:
            await _error(503, f"MCP server '{self.name}' is not running.")(scope, receive, send)
            return
        await target(scope, receive, send)


def mount_mcp(app: FastAPI, names: Iterable[str], settings, *, lockout_key: LockoutKey) -> Serve:
    """Mount `/mcp/<name>` for each name, behind McpGuard; returns `serve(servers)` for the lifespan to enter.

    In public mode the guard checks tokens with `store.verify_access` in a worker thread, on the engine the
    lifespan publishes in `app.state.engine` (looked up per request: it does not exist yet at mount time)."""
    names = tuple(names)

    async def verify(raw: str) -> dict | None:
        engine = getattr(app.state, "engine", None)
        if engine is None:  # startup has not finished
            return None
        return await anyio.to_thread.run_sync(store.verify_access, engine, raw)

    for name in names:
        guard = McpGuard(_Dispatch(app, name), public_mode=settings.public_mode, lockout_key=lockout_key,
                         name=name, verify=verify if settings.public_mode else None,
                         base_url=settings.public_base_url)
        app.mount(f"/mcp/{name}", guard)

    @asynccontextmanager
    async def serve(servers: Mapping[str, FastMCP]) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            apps = {}
            for name in names:
                http_app = servers[name].http_app(path="/", stateless_http=False)
                await stack.enter_async_context(http_app.lifespan(http_app))
                apps[name] = http_app
            app.state.mcp_http, app.state.mcp_servers = apps, dict(servers)
            try:
                yield
            finally:
                app.state.mcp_http, app.state.mcp_servers = {}, {}

    return serve

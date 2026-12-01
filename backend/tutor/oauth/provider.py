"""The OAuth 2.1 authorization server provider for the `mcp` SDK's auth routes (A3, P5-P7).

- Clients are identified only by Client ID Metadata Documents (CIMD): the client id is an `https://` URL with a
  path, and the JSON document served there names the client and its redirect URIs. Dynamic registration is off.
  The default fetcher is fastmcp's `CIMDFetcher`, which refuses private, loopback, link-local and reserved
  addresses, pins the checked address for the connection, follows no redirect and caps the size and time. A new
  one is made per fetch so this module's 300 s cache is the only one.
- `/authorize` needs `resource` (RFC 8707) to name one of the own MCP server URLs; the code, and every token from
  it, is bound to that canonical URL. The grant always holds the server's base scope (`SERVER_SCOPE`), plus the
  requested scopes that server checks; others are dropped. So a client stepping up with only the scope a 403 named
  (as the `mcp` client does) keeps the base scope every request needs.
- The learner then signs in with the passcode and consents on `/oauth/consent` (routes.py); that step creates the
  grant and the code. PKCE S256 is checked by the SDK's token endpoint.
- Every store call runs in a worker thread. Nothing here logs a token, code or document.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from sqlalchemy.engine import Engine
from starlette.concurrency import run_in_threadpool

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from backend.tutor.oauth import store
from backend.tutor.oauth.consent import UNSAFE_SCHEMES
from backend.tutor.oauth.scopes import SCOPES, SERVER_SCOPE, TOOL_SCOPES, resource_url, server_for_resource

CLIENT_CACHE_S = 300
CLIENT_CACHE_MAX = 256
FAILED_FETCH_S = 60  # a failed metadata fetch, or an invalid document, is not refetched for this long
CLIENT_ID_MAX_LEN = 2048

FetchClient = Callable[[str], Awaitable[dict]]
EngineSource = Engine | Callable[[], Engine]


async def cimd_fetch(url: str) -> dict:
    """fastmcp's SSRF-safe CIMD fetch, as a plain dict (it also checks the document's `client_id` and shape)."""
    from fastmcp.server.auth.cimd import CIMDFetcher

    doc = await CIMDFetcher(timeout=10.0).fetch(url)
    return doc.model_dump(mode="json")


def is_cimd_client_id(client_id: str) -> bool:
    """An `https://` URL with a host and a non-root path, and no login, fragment or dot segment (CIMD)."""
    if not isinstance(client_id, str) or not client_id or len(client_id) > CLIENT_ID_MAX_LEN:
        return False
    if any(ch.isspace() for ch in client_id) or "#" in client_id:
        return False
    try:
        parts = urlsplit(client_id)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        return False
    return parts.path not in ("", "/") and not any(seg in (".", "..") for seg in parts.path.split("/"))


def server_scopes(server: str) -> set[str]:
    return set(TOOL_SCOPES[server].values())


class TutorOAuthProvider:
    """Implements `mcp.server.auth.provider.OAuthAuthorizationServerProvider` over `backend.tutor.oauth.store`.

    `engine` may be a callable returning the engine: the app's engine exists only once its lifespan has started."""

    def __init__(self, engine: EngineSource, base_url: str, fetch_client: FetchClient | None = None):
        self._engine_source = engine
        self.base_url = base_url.rstrip("/")
        self.fetch_client = fetch_client or cimd_fetch
        self._clients: OrderedDict[str, tuple[float, OAuthClientInformationFull]] = OrderedDict()
        self._failed: OrderedDict[str, float] = OrderedDict()  # client id -> when its failure is forgotten

    @property
    def engine(self) -> Engine:
        source = self._engine_source
        return source if isinstance(source, Engine) else source()

    async def _store(self, fn, *args):
        return await run_in_threadpool(fn, self.engine, *args)

    # ---- clients -------------------------------------------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not is_cimd_client_id(client_id):
            return None
        now = time.monotonic()
        cached = self._clients.get(client_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        if self._failed.get(client_id, 0.0) > now:  # a recent failure: unknown, without fetching again
            return None
        try:
            doc = await self.fetch_client(client_id)
            if not isinstance(doc, dict) or doc.get("client_id") != client_id:
                raise ValueError("not a metadata document for this client id")
            uris = doc["redirect_uris"]
            if not isinstance(uris, list) or any(not isinstance(u, str) or urlsplit(u).scheme.lower()
                                                 in UNSAFE_SCHEMES for u in uris):
                raise ValueError("redirect_uris must be a list of safe URLs")
            name = doc.get("client_name")
            info = OAuthClientInformationFull(
                client_id=client_id, client_name=name if isinstance(name, str) else None,
                redirect_uris=uris, token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"], response_types=["code"], scope=" ".join(SCOPES))
        except Exception:  # an unreachable, refused or invalid document: an unknown client, not refetched for a while
            self._failed[client_id] = now + FAILED_FETCH_S
            self._failed.move_to_end(client_id)
            while len(self._failed) > CLIENT_CACHE_MAX:
                self._failed.popitem(last=False)
            return None
        self._clients[client_id] = (now + CLIENT_CACHE_S, info)
        self._clients.move_to_end(client_id)
        while len(self._clients) > CLIENT_CACHE_MAX:
            self._clients.popitem(last=False)
        return info

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Dynamic client registration is off; clients use metadata documents (CIMD).")

    # ---- authorization -------------------------------------------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        server = server_for_resource(self.base_url, params.resource or "")
        if server is None:
            raise AuthorizeError("invalid_request", "resource must be one of this server's MCP URLs")
        base = SERVER_SCOPE[server]
        if params.scopes:
            allowed = server_scopes(server)
            requested = [s for s in dict.fromkeys(params.scopes) if s in allowed]
            if not requested:
                raise AuthorizeError("invalid_scope", f"none of the requested scopes apply to the {server} server")
            scopes = list(dict.fromkeys([base, *requested]))
        else:
            scopes = [base]
        request = {"state": params.state, "scopes": scopes, "code_challenge": params.code_challenge,
                   "redirect_uri": str(params.redirect_uri),
                   "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                   "resource": resource_url(self.base_url, server)}
        raw_id = await self._store(store.create_request, client.client_id, client.client_name, request)
        return f"{self.base_url}/oauth/consent?request={raw_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = await self._store(store.load_code, authorization_code)
        if row is None:
            return None
        return AuthorizationCode(code=authorization_code, scopes=row["scopes"], expires_at=row["expires_at"],
                                 client_id=row["client_id"], code_challenge=row["code_challenge"],
                                 redirect_uri=row["redirect_uri"],
                                 redirect_uri_provided_explicitly=row["redirect_uri_explicit"],
                                 resource=row["resource"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        try:
            pair = await self._store(store.exchange_code, authorization_code.code)
        except store.InvalidGrant:
            raise TokenError("invalid_grant", "authorization code is no longer valid") from None
        return _token(pair)

    # ---- refresh -------------------------------------------------------------------------------------------------
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = await self._store(store.load_refresh, refresh_token)
        if row is None:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"],
                            expires_at=row["expires_at"], resource=row["resource"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        if any(s not in refresh_token.scopes for s in scopes):
            raise TokenError("invalid_scope", "cannot request a scope the grant does not have")
        pair = await self._store(store.rotate_refresh, refresh_token.token)
        if pair is None:
            raise TokenError("invalid_grant", "refresh token is no longer valid")
        return _token(pair)

    # ---- access tokens and revocation ----------------------------------------------------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await self._store(store.verify_access, token)
        if row is None:
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"],
                           expires_at=row["expires_at"], resource=row["resource"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await self._store(store.revoke_token, token.token)


def _token(pair: dict) -> OAuthToken:
    """The token response. The scopes are the grant's: every token of a grant carries all of them."""
    return OAuthToken(access_token=pair["access_token"], token_type="Bearer", expires_in=store.ACCESS_TTL_S,
                      scope=" ".join(pair["scopes"]), refresh_token=pair["refresh_token"])

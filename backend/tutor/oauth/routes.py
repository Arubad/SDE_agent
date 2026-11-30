"""The authorization server's routes (A3, P5-P7), mounted by the API in public mode only.

- The `mcp` SDK's `/authorize` and `/token` (registration off), over `TutorOAuthProvider`, and our `/revoke`
  (RFC 7009; the SDK's refuses a public client that sends no `client_secret`).
- Our `/.well-known/oauth-authorization-server` (RFC 8414): the SDK's document with CIMD support, our scopes and
  public clients (`none`) declared, and the issuer exactly as `PUBLIC_BASE_URL` (no trailing `/`).
- `/.well-known/oauth-protected-resource/mcp/<name>` (RFC 9728), one per own MCP server, naming its URL, this
  issuer and the scopes its tools use (`resource_metadata_routes`).
- `/api/oauth/grants` (`grants_router`): the connected clients for Settings, and revoking one. The API mounts it in
  public mode only, behind its `/api` passcode guard.
- `/oauth/consent`: GET shows the request; POST takes it (single use, whatever the outcome) and then either
  redirects with `access_denied`, re-creates it with its original deadline after a wrong (or empty) passcode,
  or creates the grant and a code. Any other decision is an error and the request stays used up. Every
  redirect goes to the redirect URI checked against the client's document at `/authorize`. The request id
  (single use, unguessable) together with the passcode is what stops a forged submission: there is no session.
- Nothing here logs.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import APIRouter
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route, request_response

from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.routes import REVOCATION_PATH, build_metadata, cors_middleware, create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware

from backend.agent import access
from backend.tutor.oauth import consent, store
from backend.tutor.oauth.provider import EngineSource, FetchClient, TutorOAuthProvider, server_scopes
from backend.tutor.oauth.scopes import SCOPES, SERVER_SCOPE, resource_url, server_for_resource

METADATA_PATH = "/.well-known/oauth-authorization-server"
CONSENT_PATH = "/oauth/consent"
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
NEVER_MATCHES = "\x00"


def _metadata(base: str, registration: ClientRegistrationOptions, revocation: RevocationOptions) -> dict:
    meta = build_metadata(AnyHttpUrl(base), None, registration, revocation).model_dump(mode="json", exclude_none=True)
    meta.update(issuer=base, scopes_supported=list(SCOPES), client_id_metadata_document_supported=True,
                token_endpoint_auth_methods_supported=["none"], revocation_endpoint_auth_methods_supported=["none"])
    return meta


def _field(form, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def oauth_routes(engine: EngineSource, settings, lockout_key: Callable[[Request], str],
                 fetch_client: FetchClient | None = None) -> list[BaseRoute]:
    """`engine` may be a callable returning the engine (the app's exists only once its lifespan has started);
    `fetch_client` replaces the CIMD fetch (tests)."""
    base = settings.public_base_url
    provider = TutorOAuthProvider(engine, base, fetch_client=fetch_client)
    registration, revocation = ClientRegistrationOptions(enabled=False), RevocationOptions(enabled=True)
    sdk_routes = [r for r in create_auth_routes(provider, issuer_url=AnyHttpUrl(base),
                                                client_registration_options=registration,
                                                revocation_options=revocation)
                  if getattr(r, "path", None) not in (METADATA_PATH, REVOCATION_PATH)]
    metadata = _metadata(base, registration, revocation)
    authenticator = ClientAuthenticator(provider)

    async def revoke_endpoint(request: Request) -> Response:
        """RFC 7009, for public clients: the SDK's handler insists on a `client_secret` field, which a CIMD client
        never sends. Unknown tokens, and other clients' tokens, answer 200 and change nothing."""
        try:
            client = await authenticator.authenticate_request(request)
        except AuthenticationError:
            return JSONResponse({"error": "unauthorized_client"}, status_code=401, headers=NO_STORE)
        form = await request.form()
        token = _field(form, "token")
        if not token:
            return JSONResponse({"error": "invalid_request", "error_description": "token is required"},
                                status_code=400, headers=NO_STORE)
        loaded = await provider.load_access_token(token) or await provider.load_refresh_token(client, token)
        if loaded is not None and loaded.client_id == client.client_id:
            await provider.revoke_token(loaded)
        return Response(status_code=200, headers=NO_STORE)

    async def metadata_endpoint(request: Request) -> Response:
        return JSONResponse(metadata, headers={"Cache-Control": "public, max-age=3600"})

    def _page(request_id: str, req: dict, **kw) -> Response:
        params = req["params"]
        server = server_for_resource(base, params["resource"]) or params["resource"]
        return consent.consent_page(request_id, req["client_id"], req["client_name"], server, params["scopes"],
                                    params["redirect_uri"], **kw)

    async def _again(req: dict, error: str, status_code: int) -> Response:
        """The request was taken; keep the learner on the page with a fresh id and the original deadline."""
        new_id = await run_in_threadpool(store.create_request, provider.engine, req["client_id"],
                                         req["client_name"], req["params"], req["expires_at"])
        return _page(new_id, req, error=error, status_code=status_code)

    async def consent_endpoint(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            req = await run_in_threadpool(store.load_request, provider.engine, request_id)
            if req is None:
                return consent.message_page(consent.EXPIRED, 400)
            return _page(request_id, req)

        form = await request.form()
        req = await run_in_threadpool(store.take_request, provider.engine, _field(form, "request"))
        if req is None:
            return consent.message_page(consent.EXPIRED, 400)
        params, decision = req["params"], _field(form, "decision")
        if decision == "deny":
            return consent.redirect_to_client(params["redirect_uri"], error="access_denied", state=params["state"])
        if decision != "allow":  # a broken form: the request stays used up
            return consent.message_page(consent.CHOOSE, 400)
        try:
            # `check_passcode` returns False for an empty code before its lockout check and without counting it;
            # an empty passcode is sent as one that can never match (no environment value holds a NUL), so it
            # counts as a wrong attempt and a locked-out client gets 429.
            ok = access.check_passcode(_field(form, "passcode") or NEVER_MATCHES, lockout_key(request))
        except access.TooManyAttempts as exc:
            return consent.message_page(str(exc), 429)
        if not ok:
            return await _again(req, consent.WRONG_PASSCODE, 401)

        def grant_and_code() -> str:
            grant_id = store.create_grant(provider.engine, req["client_id"], req["client_name"], params["resource"],
                                          params["scopes"])
            return store.issue_code(provider.engine, grant_id, params["code_challenge"], params["redirect_uri"],
                                    params["redirect_uri_provided_explicitly"])

        code = await run_in_threadpool(grant_and_code)
        return consent.redirect_to_client(params["redirect_uri"], code=code, state=params["state"])

    return [
        *sdk_routes,
        Route(METADATA_PATH, endpoint=cors_middleware(metadata_endpoint, ["GET", "OPTIONS"]),
              methods=["GET", "OPTIONS"]),
        Route(REVOCATION_PATH, endpoint=RequestBodyLimitMiddleware(
            cors_middleware(revoke_endpoint, ["POST", "OPTIONS"]), DEFAULT_MAX_REQUEST_BODY_SIZE),
              methods=["POST", "OPTIONS"]),
        Route(CONSENT_PATH, endpoint=RequestBodyLimitMiddleware(request_response(consent_endpoint),
                                                                DEFAULT_MAX_REQUEST_BODY_SIZE),
              methods=["GET", "POST"]),
    ]


def resource_metadata_routes(base: str) -> list[BaseRoute]:
    """Protected-resource metadata (RFC 9728) for each own MCP server, at the URL its 401s point to."""
    routes: list[BaseRoute] = []
    for server in SERVER_SCOPE:
        document = {"resource": resource_url(base, server), "authorization_servers": [base],
                    "scopes_supported": [s for s in SCOPES if s in server_scopes(server)],
                    "bearer_methods_supported": ["header"]}

        async def endpoint(request: Request, document: dict = document) -> Response:
            return JSONResponse(document, headers={"Cache-Control": "public, max-age=3600"})

        routes.append(Route(f"/.well-known/oauth-protected-resource/mcp/{server}",
                            endpoint=cors_middleware(endpoint, ["GET", "OPTIONS"]), methods=["GET", "OPTIONS"]))
    return routes


grants_router = APIRouter(prefix="/api/oauth")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


@grants_router.get("/grants")
def get_grants(request: Request) -> list[dict]:
    """The connected MCP clients (active grants), newest first. No token or code is ever part of a grant."""
    return [{"id": str(g["id"]), "client_id": g["client_id"], "client_name": g["client_name"],
             "resource": g["resource"], "scopes": g["scopes"], "created_at": _iso(g["created_at"]),
             "last_used_at": _iso(g["last_used_at"])} for g in store.list_grants(request.app.state.engine)]


@grants_router.delete("/grants/{grant_id}", status_code=204)
def delete_grant(grant_id: str, request: Request) -> Response:
    """Revoke a grant and every token under it: 204, or 404 when there is no active grant with that id."""
    try:
        gid = uuid.UUID(grant_id)
    except ValueError:
        gid = None
    if gid is None or not store.revoke_grant(request.app.state.engine, gid):
        return JSONResponse({"error": "No connected client with that id."}, status_code=404)
    return Response(status_code=204)

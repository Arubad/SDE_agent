"""The OAuth authorization server (A3, P5-P7): metadata, CIMD clients, passcode consent, PKCE S256 and
resource-bound codes, end to end through the app's routes."""
import base64
import hashlib
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.agent import access
from backend.core import config
from backend.tutor.api import create_app
from backend.tutor.oauth import provider as provider_mod
from backend.tutor.oauth import store
from backend.tutor.oauth.consent import redirect_source
from backend.tutor.oauth.provider import TutorOAuthProvider
from backend.tutor.oauth.scopes import SCOPES, resource_url
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://tutor.example.com"
PASS = "pw123456"
CLIENT_ID = "https://client.example/meta.json"
REDIRECT = "https://client.example/cb"
KNOWLEDGE = resource_url(BASE, "knowledge")
XSS_ID = "https://client.example/xss.json"
XSS_NAME = '<script>alert("x")</script>'
DOCS = {
    CLIENT_ID: {"client_id": CLIENT_ID, "client_name": "Test client", "redirect_uris": [REDIRECT]},
    XSS_ID: {"client_id": XSS_ID, "client_name": XSS_NAME, "redirect_uris": [REDIRECT]},
    "https://client.example/js.json": {"client_id": "https://client.example/js.json",
                                       "redirect_uris": [REDIRECT, "javascript:alert(1)"]},
    # served at one URL but naming another client
    "https://client.example/liar.json": {"client_id": CLIENT_ID, "client_name": "Liar", "redirect_uris": [REDIRECT]},
}
CSP = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://client.example; "
       "frame-ancestors 'none'")


async def fake_fetch(url: str) -> dict:
    if url in DOCS:
        return dict(DOCS[url])
    raise RuntimeError("no such document")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", PASS)
    access._failures.clear()
    yield
    access._failures.clear()


def _app(engine, tmp_path, **kw):
    kw.setdefault("public_mode", True)
    kw.setdefault("public_base_url", BASE)
    kw.setdefault("web_dist", tmp_path / "no-dist")
    settings = Settings(net_fixtures_dir=FIXTURES / "net", ingest_workers=0, ingest_agent=False, embedder="hash",
                        qdrant_url=":memory:", **kw)
    return create_app(settings, engine=engine, oauth_fetch_client=fake_fetch)


@pytest.fixture
def client(engine, tmp_path):
    with TestClient(_app(engine, tmp_path), base_url=BASE, follow_redirects=False) as c:
        yield c


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _authorize(c, challenge, **over):
    params = {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "code_challenge": challenge,
              "code_challenge_method": "S256", "state": "st-1", "resource": KNOWLEDGE, **over}
    return c.get("/authorize", params={k: v for k, v in params.items() if v is not None})


def _query(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def _consent_id(c, challenge, **over) -> str:
    r = _authorize(c, challenge, **over)
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith(f"{BASE}/oauth/consent?request=")
    return _query(r.headers["location"])["request"]


def _page_request_id(html: str) -> str:
    return re.search(r'name="request" value="([^"]+)"', html).group(1)


def _consent(c, request_id, decision="allow", passcode=PASS):
    return c.post("/oauth/consent", data={"request": request_id, "passcode": passcode, "decision": decision})


def _requests(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM oauth_requests")).scalar_one()


def _token(c, **data):
    return c.post("/token", data={"client_id": CLIENT_ID, **data})


def _code_for(c, challenge, **over) -> str:
    r = _consent(c, _consent_id(c, challenge, **over))
    assert r.status_code == 302, r.text
    return _query(r.headers["location"])["code"]


# ---- metadata ------------------------------------------------------------------------------------------------------
def test_metadata_documents(client):
    r = client.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    meta = r.json()
    assert meta["issuer"] == "https://tutor.example.com"
    assert meta["authorization_endpoint"] == f"{BASE}/authorize"
    assert meta["token_endpoint"] == f"{BASE}/token"
    assert meta["revocation_endpoint"] == f"{BASE}/revoke"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["client_id_metadata_document_supported"] is True
    assert "registration_endpoint" not in meta
    assert meta["scopes_supported"] == list(SCOPES)
    assert meta["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]  # CIMD clients are public: PKCE, no secret
    assert client.post("/register", json={"redirect_uris": [REDIRECT]}).status_code in (404, 405)  # DCR is off


# ---- the full flow -------------------------------------------------------------------------------------------------
def test_full_flow_issues_audience_bound_token(client, engine):
    verifier, challenge = _pkce()
    request_id = _consent_id(client, challenge)
    page = client.get("/oauth/consent", params={"request": request_id})
    assert page.status_code == 200
    assert "Test client" in page.text and "client.example" in page.text and "knowledge" in page.text
    assert "Read your roadmaps and the knowledge base built from them" in page.text
    assert 'name="passcode"' in page.text and 'value="allow"' in page.text and 'value="deny"' in page.text
    assert _page_request_id(page.text) == request_id  # viewing the page does not use the request up

    r = _consent(client, request_id)
    assert r.status_code == 302
    assert r.headers["location"].startswith(f"{REDIRECT}?")
    q = _query(r.headers["location"])
    assert q["state"] == "st-1" and len(q["code"]) >= 43
    assert _consent(client, request_id).status_code == 400  # the consent request is single use

    t = _token(client, grant_type="authorization_code", code=q["code"], redirect_uri=REDIRECT, code_verifier=verifier)
    assert t.status_code == 200, t.text
    assert t.headers["cache-control"] == "no-store"
    body = t.json()
    assert body["token_type"] == "Bearer" and body["scope"] == "kb:read" and body["expires_in"] == 3600
    access_info = store.verify_access(engine, body["access_token"])
    assert access_info["resource"] == KNOWLEDGE and access_info["scopes"] == ["kb:read"]
    assert access_info["client_id"] == CLIENT_ID

    # the refresh token rotates; the old one is then refused
    r1 = _token(client, grant_type="refresh_token", refresh_token=body["refresh_token"])
    assert r1.status_code == 200, r1.text
    assert r1.json()["scope"] == "kb:read" and r1.json()["refresh_token"] != body["refresh_token"]
    assert store.verify_access(engine, r1.json()["access_token"])["resource"] == KNOWLEDGE
    assert _token(client, grant_type="refresh_token", refresh_token=r1.json()["refresh_token"],
                  scope="learner:write").json()["error"] == "invalid_scope"


def test_code_replay_revokes_the_grant(client, engine):
    verifier, challenge = _pkce()
    code = _code_for(client, challenge)
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier}
    first = _token(client, **form)
    assert first.status_code == 200
    again = _token(client, **form)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert store.verify_access(engine, first.json()["access_token"]) is None


def test_wrong_verifier_and_redirect_mismatch_refused(client):
    verifier, challenge = _pkce()
    code = _code_for(client, challenge)
    bad = _token(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT,
                 code_verifier=_pkce()[0])
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
    moved = _token(client, grant_type="authorization_code", code=code, redirect_uri="https://client.example/other",
                   code_verifier=verifier)
    assert moved.status_code == 400
    ok = _token(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)
    assert ok.status_code == 200  # the failed attempts did not use the code up


def test_revoke_endpoint_revokes_the_grant(client, engine):
    verifier, challenge = _pkce()
    code = _code_for(client, challenge)
    body = _token(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT,
                  code_verifier=verifier).json()
    assert client.post("/revoke", data={"client_id": CLIENT_ID}).status_code == 400
    assert client.post("/revoke", data={"token": body["access_token"],
                                        "client_id": "https://other.example/meta.json"}).status_code == 401
    other = client.post("/revoke", data={"token": body["access_token"], "client_id": XSS_ID})
    assert other.status_code == 200  # another client's token: nothing happens
    assert store.verify_access(engine, body["access_token"]) is not None
    assert client.post("/revoke", data={"token": "unknown", "client_id": CLIENT_ID}).status_code == 200
    r = client.post("/revoke", data={"token": body["access_token"], "client_id": CLIENT_ID})
    assert r.status_code == 200
    assert store.verify_access(engine, body["access_token"]) is None
    assert store.load_refresh(engine, body["refresh_token"]) is None


def test_scopes_default_and_are_limited_to_the_server(client):
    _, challenge = _pkce()
    learner = resource_url(BASE, "learner")
    page = client.get("/oauth/consent", params={"request": _consent_id(client, challenge, resource=learner)})
    assert "Read what the tutor remembers about you and your progress" in page.text
    assert "Change what the tutor remembers" not in page.text  # no scope asked: only the base scope

    page = client.get("/oauth/consent", params={"request": _consent_id(
        client, challenge, resource=learner, scope="learner:read learner:write kb:read")})
    assert "Change what the tutor remembers about you and your mastery" in page.text
    assert "Read your roadmaps" not in page.text  # kb:read means nothing to the learner server: dropped

    page = client.get("/oauth/consent", params={"request": _consent_id(
        client, challenge, resource=learner, scope="learner:write")})  # a step-up asking for only what was missing
    assert "Change what the tutor remembers about you and your mastery" in page.text
    assert "Read what the tutor remembers about you and your progress" in page.text  # the base scope is always in

    r = _authorize(client, challenge, scope="learner:write")  # nothing the knowledge server uses
    assert r.status_code == 302 and r.headers["location"].startswith(f"{REDIRECT}?")
    assert _query(r.headers["location"])["error"] == "invalid_scope"
    r = _authorize(client, challenge, scope="admin")  # not a scope at all
    assert _query(r.headers["location"])["error"] == "invalid_scope"


# ---- refusals ------------------------------------------------------------------------------------------------------
def test_missing_or_foreign_resource_refused(client, engine):
    _, challenge = _pkce()
    before = _requests(engine)
    for resource in (None, "", "https://evil.example/mcp/knowledge", f"{BASE}/mcp/other", f"{BASE}/mcp/knowledge/x",
                     "http://tutor.example.com/mcp/knowledge"):
        r = _authorize(client, challenge, resource=resource)
        assert r.status_code == 302, resource
        assert r.headers["location"].startswith(f"{REDIRECT}?")  # errors go only to the registered redirect_uri
        q = _query(r.headers["location"])
        assert q["error"] == "invalid_request" and q["state"] == "st-1"
        assert q["error_description"] == "resource must be one of this server's MCP URLs"
    assert _requests(engine) == before
    # the host compares case-insensitively; the token is bound to the canonical URL
    request_id = _consent_id(client, challenge, resource="https://TUTOR.example.com/mcp/knowledge")
    assert store.load_request(engine, request_id)["params"]["resource"] == KNOWLEDGE


def test_unknown_client_and_bad_redirect_refused(client, engine):
    _, challenge = _pkce()
    before = _requests(engine)
    for client_id in ("https://other.example/meta.json", "plain-client", "http://client.example/meta.json",
                      "https://client.example/", "https://client.example/liar.json"):
        r = _authorize(client, challenge, client_id=client_id)
        assert r.status_code == 400, client_id
        assert "location" not in r.headers
        assert r.json()["error"] == "invalid_request"
    for redirect in ("https://evil.example/cb", "https://client.example/cb/extra", "https://client.example/cb?x=1"):
        r = _authorize(client, challenge, redirect_uri=redirect)
        assert r.status_code == 400, redirect
        assert "location" not in r.headers
    assert _requests(engine) == before
    assert client.post("/token", data={"client_id": "https://other.example/meta.json", "grant_type": "refresh_token",
                                       "refresh_token": "x"}).status_code == 401


def test_plain_pkce_refused(client, engine):
    verifier, _ = _pkce()
    before = _requests(engine)
    for over in ({"code_challenge_method": "plain", "code_challenge": verifier}, {"code_challenge": None}):
        r = _authorize(client, verifier, **over)
        assert r.status_code == 302
        assert r.headers["location"].startswith(f"{REDIRECT}?")
        q = _query(r.headers["location"])
        assert q["error"] == "invalid_request" and q["state"] == "st-1"
    assert _requests(engine) == before


@pytest.mark.anyio
async def test_provider_client_documents(engine):
    calls = []

    async def fetch(url):
        calls.append(url)
        return await fake_fetch(url)

    provider = TutorOAuthProvider(engine, BASE, fetch_client=fetch)
    info = await provider.get_client(CLIENT_ID)
    assert info.client_id == CLIENT_ID and info.client_name == "Test client"
    assert [str(u) for u in info.redirect_uris] == [REDIRECT]
    assert info.token_endpoint_auth_method == "none" and info.client_secret is None
    assert info.grant_types == ["authorization_code", "refresh_token"] and info.response_types == ["code"]
    assert info.scope == " ".join(SCOPES)
    assert await provider.get_client(CLIENT_ID) is not None
    assert calls == [CLIENT_ID]  # cached
    for bad in ("https://client.example/liar.json", "https://other.example/meta.json", "plain",
                "https://user@client.example/meta.json", "https://client.example/meta.json#x",
                "https://client.example/a/../meta.json", "https://client.example/js.json"):
        assert await provider.get_client(bad) is None, bad
    with pytest.raises(NotImplementedError):
        await provider.register_client(info)


@pytest.mark.anyio
async def test_cimd_fetch_failure_is_cached_for_60s(engine, monkeypatch):
    calls = []

    async def fetch(url):
        calls.append(url)
        raise RuntimeError("unreachable")

    clock = [1000.0]
    monkeypatch.setattr(provider_mod.time, "monotonic", lambda: clock[0])
    provider = TutorOAuthProvider(engine, BASE, fetch_client=fetch)
    url = "https://down.example/meta.json"
    assert await provider.get_client(url) is None
    assert await provider.get_client(url) is None
    assert calls == [url]  # the second call within 60 s did not fetch
    assert await provider.get_client("https://down.example/other.json") is None
    assert len(calls) == 2  # another client id is not covered
    clock[0] += 61
    assert await provider.get_client(url) is None
    assert calls.count(url) == 2  # the window has passed


@pytest.mark.anyio
@pytest.mark.parametrize("doc", [
    ["not", "a", "dict"],
    {"client_id": "https://bad.example/other.json", "redirect_uris": ["https://bad.example/cb"]},
    {"client_id": "https://bad.example/meta.json", "redirect_uris": ["javascript:alert(1)"]},
    {"client_id": "https://bad.example/meta.json", "redirect_uris": "https://bad.example/cb"},
    {"client_id": "https://bad.example/meta.json"},
])
async def test_cimd_invalid_document_is_cached_as_a_failure(engine, monkeypatch, doc):
    """An invalid metadata document (not an object, another client_id, an unsafe or malformed redirect_uris) is
    remembered like a failed fetch: no refetch for 60 s."""
    calls = []

    async def fetch(url):
        calls.append(url)
        return doc

    clock = [1000.0]
    monkeypatch.setattr(provider_mod.time, "monotonic", lambda: clock[0])
    provider = TutorOAuthProvider(engine, BASE, fetch_client=fetch)
    url = "https://bad.example/meta.json"
    assert await provider.get_client(url) is None
    assert await provider.get_client(url) is None
    assert calls == [url] and url in provider._failed
    clock[0] += 61
    assert await provider.get_client(url) is None
    assert calls == [url, url]


@pytest.mark.anyio
async def test_cimd_failure_cache_is_bounded(engine):
    async def fetch(url):
        raise RuntimeError("unreachable")

    provider = TutorOAuthProvider(engine, BASE, fetch_client=fetch)
    for i in range(provider_mod.CLIENT_CACHE_MAX + 10):
        await provider.get_client(f"https://down.example/{i}.json")
    assert len(provider._failed) == provider_mod.CLIENT_CACHE_MAX
    assert "https://down.example/0.json" not in provider._failed  # oldest out first


# ---- the consent page ----------------------------------------------------------------------------------------------
def test_form_action_source_for_redirect_uris():
    assert redirect_source("https://Claude.ai/api/mcp/auth_callback") == "https://claude.ai"
    assert redirect_source("http://127.0.0.1:33418/callback") == "http://127.0.0.1:33418"
    assert redirect_source("http://[::1]:8080/cb") == "http://[::1]:8080"
    assert redirect_source("cursor://anysphere.cursor-mcp/oauth/callback") == "cursor:"
    for unsafe in ("javascript:alert(1)", "data:text/html,x", "https://a.example;script-src */cb",
                   "https://a.example'/cb", "not a url"):
        assert redirect_source(unsafe) is None, unsafe


def _assert_headers(r, csp=CSP):
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["content-security-policy"] == csp
    assert r.headers["cache-control"] == "no-store"


def test_consent_page_headers_and_lockout(client, engine):
    _, challenge = _pkce()
    request_id = _consent_id(client, challenge)
    page = client.get("/oauth/consent", params={"request": request_id})
    _assert_headers(page)
    assert page.headers["content-type"].startswith("text/html")

    for attempt in range(5):
        r = _consent(client, request_id, passcode=f"wrong-{attempt}")
        assert r.status_code == 401, attempt
        assert "Wrong passcode" in r.text
        _assert_headers(r)
        new_id = _page_request_id(r.text)
        assert new_id != request_id
        assert _consent(client, request_id).status_code == 400  # the old id is gone: single use
        request_id = new_id
    r = _consent(client, request_id)  # even the right passcode, once locked out
    assert r.status_code == 429
    assert "Too many wrong passcodes" in r.text
    assert "code=" not in r.headers.get("location", "")

    for missing in ({"request": "nope"}, {}):
        gone = client.get("/oauth/consent", params=missing)
        assert gone.status_code == 400
        assert "This sign-in link expired. Start again from your MCP client." in gone.text
        _assert_headers(gone, csp="default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                  "frame-ancestors 'none'")
    assert _consent(client, "nope").status_code == 400
    expired = _consent_id(client, challenge)
    with engine.begin() as conn:
        conn.execute(text("UPDATE oauth_requests SET expires_at = now() - interval '1 second' WHERE id_hash = :h"),
                     {"h": hashlib.sha256(expired.encode()).hexdigest()})
    assert client.get("/oauth/consent", params={"request": expired}).status_code == 400


def test_consent_page_escapes_client_name(client):
    _, challenge = _pkce()
    page = client.get("/oauth/consent", params={"request": _consent_id(client, challenge, client_id=XSS_ID)})
    assert page.status_code == 200
    assert XSS_NAME not in page.text
    assert "&lt;script&gt;" in page.text


def _expires_at(engine, request_id):
    with engine.connect() as conn:
        return conn.execute(text("SELECT expires_at FROM oauth_requests WHERE id_hash = :h"),
                            {"h": hashlib.sha256(request_id.encode()).hexdigest()}).scalar_one()


def test_wrong_passcode_keeps_the_original_deadline(client, engine):
    """Re-creating the request after a wrong passcode never extends its 600 s life (P7)."""
    _, challenge = _pkce()
    request_id = _consent_id(client, challenge)
    with engine.begin() as conn:  # as if the learner opened the page 500 s ago
        conn.execute(text("UPDATE oauth_requests SET expires_at = now() + interval '100 seconds' WHERE id_hash = :h"),
                     {"h": hashlib.sha256(request_id.encode()).hexdigest()})
    deadline = _expires_at(engine, request_id)
    r = _consent(client, request_id, passcode="wrong")
    assert r.status_code == 401
    kept = _expires_at(engine, _page_request_id(r.text))
    assert kept <= deadline and (deadline - kept).total_seconds() < 1  # carried in whole seconds, never later


def test_empty_passcode_counts_and_bad_decision_ends_the_request(client):
    _, challenge = _pkce()
    request_id = _consent_id(client, challenge)
    r = _consent(client, request_id, decision="maybe")  # not allow or deny: an error, and the request is used up
    assert r.status_code == 400 and "Choose Allow or Deny" in r.text
    assert 'name="request"' not in r.text
    assert _consent(client, request_id).status_code == 400

    request_id = _consent_id(client, challenge)
    for attempt in range(5):  # an empty passcode is a wrong attempt: it counts towards the lockout
        r = _consent(client, request_id, passcode="")
        assert r.status_code == 401 and "Wrong passcode" in r.text, attempt
        request_id = _page_request_id(r.text)
    r = _consent(client, request_id, passcode="")
    assert r.status_code == 429  # locked out: no fresh request for an empty passcode either
    assert "Too many wrong passcodes" in r.text


def test_right_passcode_after_a_wrong_one(client):
    _, challenge = _pkce()
    r = _consent(client, _consent_id(client, challenge), passcode="")
    assert r.status_code == 401
    r = _consent(client, _page_request_id(r.text))
    assert r.status_code == 302 and "code" in _query(r.headers["location"])


def _grants(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM oauth_grants")).scalar_one()


def test_deny_redirects_access_denied(client, engine):
    _, challenge = _pkce()
    request_id = _consent_id(client, challenge)
    before = _grants(engine)
    r = _consent(client, request_id, decision="deny", passcode="")
    assert r.status_code == 302
    assert r.headers["location"].startswith(f"{REDIRECT}?")
    assert _query(r.headers["location"]) == {"error": "access_denied", "state": "st-1"}
    assert _consent(client, request_id).status_code == 400
    assert _grants(engine) == before


def test_routes_absent_when_not_public(engine, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>spa</title>")
    with local_client(_app(engine, tmp_path, public_mode=False, public_base_url=None, web_dist=dist)) as c:
        for path in ("/.well-known/oauth-authorization-server", "/oauth/consent", "/oauth/consent?request=x"):
            assert c.get(path).status_code == 404, path
        assert c.post("/oauth/consent", data={"request": "x"}).status_code in (404, 405)
        assert c.get("/roadmaps").text.startswith("<!doctype html>")  # the SPA still serves its pages
    with TestClient(_app(engine, tmp_path, web_dist=dist), base_url=BASE) as c:  # public mode, SPA present
        assert c.get("/.well-known/oauth-authorization-server").status_code == 200
        assert c.get("/.well-known/other").status_code == 404
        assert c.get("/oauth/other").status_code == 404

"""The own MCP servers in public mode take only OAuth access tokens (A3, P5, P6): one server per token, a scope per
tool checked at the HTTP level, protected-resource metadata (RFC 9728), and grants revocable from Settings."""
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.agent import access
from backend.core import config
from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.oauth import store
from backend.tutor.oauth.scopes import resource_url
from backend.tutor.repo import create_roadmap
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://tutor.example.com"
PASS = "pw123456"
CLIENT_ID = "https://client.example/meta.json"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}}}
SPEC = {"title": "T", "goals": [], "weekly_hours": None, "stages": [
    {"id": "s1", "title": "S1", "timeframe": None, "summary": "", "resources": [], "practice_goals": [],
     "skills": [{"id": "a", "title": "A", "objectives": [], "prerequisites": []}]}]}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", PASS)
    access._failures.clear()
    yield
    access._failures.clear()


def _settings(tmp_path, **kw):
    kw.setdefault("public_mode", True)
    if kw["public_mode"]:
        kw.setdefault("public_base_url", BASE)
    return Settings(net_fixtures_dir=FIXTURES / "net", ingest_workers=0, ingest_agent=False, embedder="hash",
                    qdrant_url=":memory:", web_dist=tmp_path / "no-dist", **kw)


@pytest.fixture
def client(engine, tmp_path):
    with TestClient(create_app(_settings(tmp_path), engine=engine), base_url=BASE) as c:
        yield c


def _mint(engine, server: str, scopes: list[str]) -> tuple[str, uuid.UUID]:
    """An access token for one server, through the store as `/token` would issue it."""
    grant_id = store.create_grant(engine, CLIENT_ID, "Test client", resource_url(BASE, server), scopes)
    code = store.issue_code(engine, grant_id, "c" * 43, "https://client.example/cb", True)
    return store.exchange_code(engine, code)["access_token"], grant_id


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _post(c, server, body, token=None, **headers):
    auth = _bearer(token) if token else {}
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return c.post(f"/mcp/{server}/", content=content, headers={**MCP_HEADERS, **auth, **headers})


def _rpc(r) -> dict:
    """The JSON-RPC reply, from a JSON or an SSE response."""
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[len("data: "):] for line in r.text.splitlines() if line.startswith("data: ")]
        return json.loads(data[-1])
    return r.json()


def _session(c, server, token) -> dict:
    """Initialize a session; the headers for the requests that follow."""
    r = _post(c, server, INIT, token)
    assert r.status_code == 200, r.text
    headers = {"mcp-session-id": r.headers["mcp-session-id"], "mcp-protocol-version": "2025-06-18"}
    done = _post(c, server, {"jsonrpc": "2.0", "method": "notifications/initialized"}, token, **headers)
    assert done.status_code == 202, done.text
    return headers


def _call(tool, args=None, rpc_id=2) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}


def _challenge(r) -> str:
    return r.headers.get("www-authenticate", "")


def _metadata_url(server: str) -> str:
    return f"{BASE}/.well-known/oauth-protected-resource/mcp/{server}"


def _facts(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM learner_facts")).scalar_one()


@pytest.fixture
def consent_on(engine):
    """Personal memory on, so a `remember` that got through would write; restored afterwards."""
    with session_scope(engine) as s:
        s.execute(text("INSERT INTO learner_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))  # memory tests drop it
        before = s.execute(text("SELECT consent_personal FROM learner_settings WHERE id = 1")).scalar_one()
        s.execute(text("UPDATE learner_settings SET consent_personal = true WHERE id = 1"))
    yield
    with session_scope(engine) as s:
        s.execute(text("UPDATE learner_settings SET consent_personal = :v WHERE id = 1"), {"v": before})


# ---- the token ---------------------------------------------------------------------------------------------------
def test_token_audience_is_one_server(client, engine):
    token, _ = _mint(engine, "knowledge", ["kb:read"])
    assert _post(client, "knowledge", INIT, token).status_code == 200
    r = _post(client, "learner", INIT, token)
    assert r.status_code == 401
    challenge = _challenge(r)
    assert challenge.startswith("Bearer ")
    assert 'error="invalid_token"' in challenge
    assert 'scope="learner:read"' in challenge
    assert f'resource_metadata="{_metadata_url("learner")}"' in challenge
    # no token at all, and a refresh token used as an access token
    missing = _post(client, "knowledge", INIT)
    assert missing.status_code == 401
    assert f'resource_metadata="{_metadata_url("knowledge")}"' in _challenge(missing)
    grant = store.create_grant(engine, CLIENT_ID, "Test client", resource_url(BASE, "knowledge"), ["kb:read"])
    refresh = store.exchange_code(engine, store.issue_code(engine, grant, "c" * 43, "https://client.example/cb",
                                                           True))["refresh_token"]
    assert _post(client, "knowledge", INIT, refresh).status_code == 401
    assert _post(client, "knowledge", INIT, "x" * 43).status_code == 401


def test_missing_token_401_has_no_error_param(client):
    r = _post(client, "knowledge", INIT)
    assert r.status_code == 401
    challenge = _challenge(r)
    assert "error=" not in challenge  # RFC 6750 section 3.1: no error code when the request had no credentials
    assert f'resource_metadata="{_metadata_url("knowledge")}"' in challenge
    assert 'scope="kb:read"' in challenge
    # a presented but bad token still names the error
    assert 'error="invalid_token"' in _challenge(_post(client, "knowledge", INIT, "x" * 43))


def test_client_disconnect_mid_body_logs_no_traceback(client, engine, caplog):
    token, _ = _mint(engine, "knowledge", ["kb:read"])
    sent = []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "https", "path": "/mcp/knowledge/", "raw_path": b"/mcp/knowledge/", "query_string": b"",
             "root_path": "", "server": ("tutor.example.com", 443), "client": ("203.0.113.9", 5000),
             "headers": [(b"host", b"tutor.example.com"), (b"authorization", f"Bearer {token}".encode()),
                         (b"content-type", b"application/json")]}
    messages = iter([{"type": "http.request", "body": b'{"jsonrpc"', "more_body": True},
                     {"type": "http.disconnect"}])

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    async def run():
        await client.app(scope, receive, send)

    with caplog.at_level("DEBUG"):
        client.portal.call(run)
    assert [m.get("status") for m in sent if m["type"] == "http.response.start"] == [499]  # nobody to tell
    assert not [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL") or r.exc_info]


def test_passcode_bearer_no_longer_works(client):
    for auth in (f"Bearer {PASS}", f"bearer {PASS}", PASS):
        r = _post(client, "knowledge", INIT, Authorization=auth)
        assert r.status_code == 401, auth
        assert ('error="invalid_token"' in _challenge(r)) == auth.lower().startswith("bearer")
    # an unknown token is not a passcode guess: no lockout
    r = _post(client, "knowledge", INIT, Authorization=f"Bearer {PASS}")
    assert r.status_code == 401


def test_token_without_the_server_scope_is_403(client, engine):
    token, _ = _mint(engine, "learner", ["learner:write"])
    r = _post(client, "learner", INIT, token)
    assert r.status_code == 403
    assert 'error="insufficient_scope"' in _challenge(r)
    assert 'scope="learner:write learner:read"' in _challenge(r)  # the token's scopes plus the one needed
    assert f'resource_metadata="{_metadata_url("learner")}"' in _challenge(r)


def test_origin_check_is_kept_in_public_mode(client, engine):
    token, _ = _mint(engine, "knowledge", ["kb:read"])
    assert _post(client, "knowledge", INIT, token, Origin="https://evil.example").status_code == 403


# ---- scopes per tool ---------------------------------------------------------------------------------------------
def test_read_scope_cannot_call_write_tool(client, engine, consent_on):
    slug = f"oauth-{uuid.uuid4().hex[:8]}"
    with session_scope(engine) as s:
        create_roadmap(s, slug=slug, title="OAuth", source_text="x").spec = SPEC
    token, _ = _mint(engine, "learner", ["learner:read"])
    headers = _session(client, "learner", token)
    ok = _post(client, "learner", _call("get_progress", {"roadmap": slug}), token, **headers)
    assert ok.status_code == 200, ok.text
    reply = _rpc(ok)
    assert not reply["result"].get("isError"), reply
    assert "skill_id" in json.dumps(reply["result"])

    before = _facts(engine)
    refused = _post(client, "learner", _call("remember", {"text": "likes tea"}, 3), token, **headers)
    assert refused.status_code == 403
    assert 'error="insufficient_scope"' in _challenge(refused)
    assert 'scope="learner:read learner:write"' in _challenge(refused)  # step-up: current scopes plus the needed
    assert f'resource_metadata="{_metadata_url("learner")}"' in _challenge(refused)
    # in a batch, and with a content type the transport would refuse anyway
    batch = [_call("get_progress", {"roadmap": slug}, 4), _call("remember", {"text": "likes tea"}, 5)]
    for r in (_post(client, "learner", batch, token, **headers),
              _post(client, "learner", _call("remember", {"text": "likes tea"}, 6), token,
                    **{**headers, "Content-Type": "text/plain"})):
        assert r.status_code == 403 and 'scope="learner:read learner:write"' in _challenge(r)
    assert _facts(engine) == before

    # the same call with the write scope goes through
    writer, _ = _mint(engine, "learner", ["learner:read", "learner:write"])
    wheaders = _session(client, "learner", writer)
    written = _post(client, "learner", _call("remember", {"text": "likes oolong tea"}, 7), writer, **wheaders)
    assert written.status_code == 200, written.text
    assert not _rpc(written)["result"].get("isError"), written.text
    assert _facts(engine) == before + 1
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM learner_facts WHERE text = 'likes oolong tea'"))


def test_unknown_tool_is_403(client, engine):
    """A plain 403, not an `insufficient_scope` challenge: a typo must not start a re-consent loop."""
    token, _ = _mint(engine, "knowledge", ["kb:read"])
    headers = _session(client, "knowledge", token)
    for params in ({"name": "nope", "arguments": {}}, {"name": "remember", "arguments": {}}, {"arguments": {}},
                   {"name": ["search"]}, None):
        body = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params}
        r = _post(client, "knowledge", body, token, **headers)
        assert r.status_code == 403, params
        assert r.json() == {"error": "unknown tool"}
        assert "insufficient_scope" not in _challenge(r) and "www-authenticate" not in r.headers
    ok = _post(client, "knowledge", _call("list_roadmaps"), token, **headers)
    assert ok.status_code == 200 and "result" in _rpc(ok)


def test_ingestion_scopes(client, engine):
    token, _ = _mint(engine, "ingestion", ["kb:read"])
    headers = _session(client, "ingestion", token)
    r = _post(client, "ingestion", _call("create_roadmap", {"text": "x"}), token, **headers)
    assert r.status_code == 403 and 'scope="kb:read ingest:write"' in _challenge(r)
    r = _post(client, "ingestion", _call("ingestion_status", {"roadmap": "missing"}), token, **headers)
    assert r.status_code == 200


def test_body_over_1mib_is_413(client, engine):
    token, _ = _mint(engine, "knowledge", ["kb:read"])
    headers = _session(client, "knowledge", token)
    big = json.dumps(_call("search", {"query": "x" * (1024 * 1024)})).encode()
    assert _post(client, "knowledge", big, token, **headers).status_code == 413
    # without a Content-Length (chunked): counted while reading
    chunks = iter([b"x" * 600_000, b"x" * 600_000])
    r = client.post("/mcp/knowledge/", content=chunks, headers={**MCP_HEADERS, **_bearer(token), **headers})
    assert r.status_code == 413
    # just under the cap is read and replayed to the server
    under = json.dumps(_call("search", {"query": "pods", "roadmap": "none"}) | {"pad": "y" * 1_000_000}).encode()
    assert len(under) <= 1024 * 1024
    assert _post(client, "knowledge", under, token, **headers).status_code == 200


def test_step_up_with_only_the_challenged_scope(engine, tmp_path, consent_on):
    """A client that re-authorizes with only the scope a 403 named (the pinned `mcp` client asks for exactly the
    challenged scope) still gets the server's base scope, so the new token can initialize and call the tool."""
    from backend.tutor.tests import test_oauth_flow as flow

    flow_app = create_app(_settings(tmp_path), engine=engine, oauth_fetch_client=flow.fake_fetch)
    with TestClient(flow_app, base_url=BASE, follow_redirects=False) as c:
        learner = resource_url(BASE, "learner")

        def sign_in(**over) -> dict:
            verifier, challenge = flow._pkce()
            code = flow._code_for(c, challenge, resource=learner, **over)
            t = flow._token(c, grant_type="authorization_code", code=code, redirect_uri=flow.REDIRECT,
                            code_verifier=verifier)
            assert t.status_code == 200, t.text
            return t.json()

        first = sign_in()  # no scope asked: the base scope only
        assert first["scope"] == "learner:read"
        headers = _session(c, "learner", first["access_token"])
        refused = _post(c, "learner", _call("remember", {"text": "likes green tea"}), first["access_token"],
                        **headers)
        assert refused.status_code == 403
        assert 'error="insufficient_scope"' in _challenge(refused)
        assert 'scope="learner:read learner:write"' in _challenge(refused)

        stepped = sign_in(scope="learner:write")  # only the scope that was missing
        assert set(stepped["scope"].split()) == {"learner:read", "learner:write"}
        before = _facts(engine)
        headers = _session(c, "learner", stepped["access_token"])  # initialize works with the new token
        written = _post(c, "learner", _call("remember", {"text": "likes green tea"}), stepped["access_token"],
                        **headers)
        assert written.status_code == 200, written.text
        assert not _rpc(written)["result"].get("isError"), written.text
        assert _facts(engine) == before + 1
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM learner_facts WHERE text = 'likes green tea'"))


# ---- revoking ----------------------------------------------------------------------------------------------------
def test_revoked_grant_stops_next_request(client, engine):
    token, grant_id = _mint(engine, "knowledge", ["kb:read"])
    headers = _session(client, "knowledge", token)
    assert client.get("/api/oauth/grants").status_code == 401  # behind the /api passcode guard
    code = {"X-Access-Code": PASS}
    listed = client.get("/api/oauth/grants", headers=code)
    assert listed.status_code == 200
    row = next(g for g in listed.json() if g["id"] == str(grant_id))
    assert row["client_id"] == CLIENT_ID and row["client_name"] == "Test client"
    assert row["resource"] == resource_url(BASE, "knowledge") and row["scopes"] == ["kb:read"]
    assert row["created_at"] and row["last_used_at"]  # the session above used it
    assert set(row) == {"id", "client_id", "client_name", "resource", "scopes", "created_at", "last_used_at"}
    assert token not in listed.text

    assert client.delete(f"/api/oauth/grants/{grant_id}").status_code == 401
    gone = client.delete(f"/api/oauth/grants/{grant_id}", headers=code)
    assert gone.status_code == 204 and gone.content == b""
    r = _post(client, "knowledge", _call("list_roadmaps"), token, **headers)
    assert r.status_code == 401 and 'error="invalid_token"' in _challenge(r)
    assert all(g["id"] != str(grant_id) for g in client.get("/api/oauth/grants", headers=code).json())
    assert client.delete(f"/api/oauth/grants/{grant_id}", headers=code).status_code == 404
    assert client.delete(f"/api/oauth/grants/{uuid.uuid4()}", headers=code).status_code == 404
    assert client.delete("/api/oauth/grants/not-a-uuid", headers=code).status_code == 404


# ---- protected-resource metadata ---------------------------------------------------------------------------------
@pytest.mark.parametrize("server, scopes", [
    ("knowledge", ["kb:read"]),
    ("learner", ["learner:read", "learner:write"]),
    ("ingestion", ["kb:read", "ingest:write"]),
    ("web", ["web:read"]),
])
def test_protected_resource_metadata(client, server, scopes):
    r = client.get(f"/.well-known/oauth-protected-resource/mcp/{server}", headers={"Origin": "https://claude.ai"})
    assert r.status_code == 200
    assert r.json() == {"resource": resource_url(BASE, server), "authorization_servers": [BASE],
                        "scopes_supported": scopes, "bearer_methods_supported": ["header"]}
    assert r.headers["access-control-allow-origin"] == "*"


def test_protected_resource_metadata_unknown_server(client):
    assert client.get("/.well-known/oauth-protected-resource/mcp/nothing").status_code == 404


# ---- loopback mode -----------------------------------------------------------------------------------------------
def test_loopback_mode_unchanged(engine, tmp_path):
    with local_client(create_app(_settings(tmp_path, public_mode=False), engine=engine)) as c:
        for server in ("knowledge", "learner", "ingestion", "web"):
            r = c.post(f"/mcp/{server}/", json=INIT, headers=MCP_HEADERS)
            assert r.status_code == 200, (server, r.text)
        assert c.get("/api/oauth/grants").status_code == 404
        assert c.delete(f"/api/oauth/grants/{uuid.uuid4()}").status_code == 404
        assert c.get("/.well-known/oauth-protected-resource/mcp/knowledge").status_code == 404

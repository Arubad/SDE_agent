"""The OAuth data layer (A3, P4-P7): scopes per tool, and the hashed request/grant/code/token store."""
import hashlib
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from backend.tutor.db import make_engine
from backend.tutor.ingest.embed import make_embedder
from backend.tutor.ingest.index import make_index
from backend.tutor.ingest.net import make_net
from backend.tutor.mcp import OWN_SERVERS
from backend.tutor.mcp.build import build_own_servers
from backend.tutor.oauth import store
from backend.tutor.oauth.scopes import SCOPES, SERVER_SCOPE, TOOL_SCOPES, resource_url, server_for_resource
from backend.tutor.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"
DOWN_URL = "postgresql+psycopg://x:y@127.0.0.1:9/z"
BASE = "https://tutor.example.com"
TABLES = ("oauth_requests", "oauth_grants", "oauth_codes", "oauth_tokens")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _grant(engine, server="learner", scopes=("learner:read",)):
    return store.create_grant(engine, "https://client.example/meta.json", "Test client",
                              resource_url(BASE, server), list(scopes))


def _code(engine, grant_id):
    return store.issue_code(engine, grant_id, "challenge-abc", "https://client.example/cb", True)


def _tokens(engine, **kw):
    grant_id = _grant(engine, **kw)
    return grant_id, store.exchange_code(engine, _code(engine, grant_id))


def _expire(engine, table, key_col, raw):
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE {table} SET expires_at = now() - interval '1 second' WHERE {key_col} = :h"),
                     {"h": _sha(raw)})


def _listed(engine, grant_id) -> bool:
    return any(g["id"] == grant_id for g in store.list_grants(engine))


def _count(engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_grant_and_code_are_one_transaction(engine, monkeypatch):
    before = _count(engine, "oauth_grants")
    code = store.create_grant_and_code(engine, "https://client.example/meta.json", "Test client",
                                       resource_url(BASE, "learner"), ["learner:read"], "challenge-abc",
                                       "https://client.example/cb", True)
    assert _count(engine, "oauth_grants") == before + 1
    assert store.load_code(engine, code)["scopes"] == ["learner:read"]
    # a code insert that fails leaves no grant behind
    monkeypatch.setattr(store, "_hash", lambda raw: None)  # code_hash is NOT NULL
    with pytest.raises(Exception):  # noqa: B017
        store.create_grant_and_code(engine, "https://client.example/meta.json", "Test client",
                                    resource_url(BASE, "learner"), ["learner:read"], "challenge-abc",
                                    "https://client.example/cb", True)
    assert _count(engine, "oauth_grants") == before + 1


# ---- scopes --------------------------------------------------------------------------------------------------------
@pytest.mark.anyio
async def test_tool_scopes_cover_every_tool(tmp_path):
    settings = Settings(net_fixtures_dir=FIXTURES / "net", ingest_workers=0, ingest_agent=False, embedder="hash",
                        qdrant_url=":memory:", web_dist=tmp_path / "no-dist")
    eng = make_engine(DOWN_URL)
    try:
        embedder = make_embedder(settings)
        servers = build_own_servers(eng, make_net(settings, eng), make_index(settings, embedder), embedder, settings,
                                    None)
        assert set(servers) == set(OWN_SERVERS) == set(TOOL_SCOPES) == set(SERVER_SCOPE)
        for name, server in servers.items():
            assert set(TOOL_SCOPES[name]) == {t.name for t in await server.list_tools()}, name
            assert set(TOOL_SCOPES[name].values()) <= set(SCOPES), name
    finally:
        eng.dispose()


def test_scope_table_values():
    assert SCOPES == ("kb:read", "learner:read", "learner:write", "ingest:write", "web:read")
    assert SERVER_SCOPE == {"knowledge": "kb:read", "learner": "learner:read", "ingestion": "kb:read",
                            "web": "web:read"}
    assert set(TOOL_SCOPES["knowledge"].values()) == {"kb:read"}
    assert TOOL_SCOPES["learner"] == {"recall": "learner:read", "list_facts": "learner:read",
                                      "get_progress": "learner:read", "remember": "learner:write",
                                      "forget": "learner:write", "set_mastery": "learner:write"}
    assert TOOL_SCOPES["ingestion"] == {"create_roadmap": "ingest:write", "approve_roadmap": "ingest:write",
                                        "ingestion_status": "kb:read", "wait_for_ingestion": "kb:read",
                                        "ingestion_report": "kb:read"}
    assert TOOL_SCOPES["web"] == {"search": "web:read", "fetch": "web:read"}


def test_resource_urls():
    assert resource_url(BASE, "knowledge") == "https://tutor.example.com/mcp/knowledge"
    for name in OWN_SERVERS:
        assert server_for_resource(BASE, resource_url(BASE, name)) == name
        assert server_for_resource(BASE, resource_url(BASE, name) + "/") == name
    assert server_for_resource(BASE, "https://tutor.example.com/mcp/other") is None
    assert server_for_resource(BASE, "https://evil.example/mcp/knowledge") is None
    assert server_for_resource(BASE, "https://tutor.example.com/mcp/knowledge/x") is None
    assert server_for_resource(BASE, "") is None
    # scheme and host compare case-insensitively; the path exactly, with one trailing `/` tolerated
    assert server_for_resource(BASE, "https://TUTOR.example.com/mcp/knowledge") == "knowledge"
    assert server_for_resource(BASE, "HTTPS://Tutor.Example.COM/mcp/learner/") == "learner"
    assert server_for_resource(BASE, "https://tutor.example.com/MCP/knowledge") is None
    assert server_for_resource(BASE, "https://tutor.example.com/mcp/knowledge//") is None
    assert server_for_resource(BASE, "https://tutor.example.com/mcp/knowledge?x=1") is None
    assert server_for_resource(BASE, "https://tutor.example.com/mcp/knowledge#f") is None
    assert server_for_resource(BASE, "http://tutor.example.com/mcp/knowledge") is None


# ---- the store -----------------------------------------------------------------------------------------------------
def test_only_hashes_are_stored(engine):
    request_id = store.create_request(engine, "https://client.example/meta.json", "Test client",
                                      {"redirect_uri": "https://client.example/cb", "scopes": ["kb:read"]})
    grant_id = _grant(engine)
    code = _code(engine, grant_id)
    out = store.exchange_code(engine, code)
    secrets_ = [request_id, code, out["access_token"], out["refresh_token"]]
    assert all(len(s) >= 43 for s in secrets_)  # token_urlsafe(32)
    with engine.connect() as conn:
        dump = "\n".join(r[0] for table in TABLES
                         for r in conn.execute(text(f"SELECT row_to_json(t)::text FROM {table} t")))
        assert grant_id.hex in dump.replace("-", "")  # the dump is not empty
        assert conn.execute(text("SELECT count(*) FROM oauth_codes WHERE code_hash = :h"),
                            {"h": _sha(code)}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM oauth_tokens WHERE token_hash IN (:a, :r)"),
                            {"a": _sha(out["access_token"]), "r": _sha(out["refresh_token"])}).scalar_one() == 2
        assert conn.execute(text("SELECT count(*) FROM oauth_requests WHERE id_hash = :h"),
                            {"h": _sha(request_id)}).scalar_one() == 1
    for raw in secrets_:
        assert raw not in dump


def test_exchange_returns_the_grant(engine):
    grant_id, out = _tokens(engine, server="ingestion", scopes=("kb:read", "ingest:write"))
    assert out["grant_id"] == grant_id
    assert out["expires_in"] == 3600
    assert out["scopes"] == ["kb:read", "ingest:write"]
    assert out["resource"] == "https://tutor.example.com/mcp/ingestion"
    assert out["access_token"] != out["refresh_token"]
    info = store.verify_access(engine, out["access_token"])
    assert info["grant_id"] == grant_id and info["client_id"] == "https://client.example/meta.json"
    assert info["scopes"] == ["kb:read", "ingest:write"] and info["resource"] == out["resource"]
    assert isinstance(info["expires_at"], int)
    # A refresh token is not an access token.
    assert store.verify_access(engine, out["refresh_token"]) is None
    assert store.verify_access(engine, "unknown") is None
    with engine.connect() as conn:
        lifetimes = dict(conn.execute(text(
            "SELECT kind, round(extract(epoch FROM expires_at - now())) FROM oauth_tokens WHERE grant_id = :g"),
            {"g": grant_id}).all())
    assert abs(lifetimes["access"] - 3600) <= 5
    assert abs(lifetimes["refresh"] - 30 * 86400) <= 5


def test_code_single_use_and_expiry(engine):
    grant_id = _grant(engine)
    code = _code(engine, grant_id)
    loaded = store.load_code(engine, code)
    assert loaded["grant_id"] == grant_id
    assert loaded["code_challenge"] == "challenge-abc"
    assert loaded["redirect_uri"] == "https://client.example/cb" and loaded["redirect_uri_explicit"] is True
    assert loaded["scopes"] == ["learner:read"] and loaded["resource"] == resource_url(BASE, "learner")
    assert loaded["client_id"] == "https://client.example/meta.json"
    assert isinstance(loaded["expires_at"], int)
    store.exchange_code(engine, code)
    assert store.load_code(engine, code) is None  # used (and replayed: see test_code_replay_revokes_grant)
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, code)

    grant_id = _grant(engine)  # the replay above revoked the first grant
    expired = _code(engine, grant_id)
    _expire(engine, "oauth_codes", "code_hash", expired)
    assert store.load_code(engine, expired) is None
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, expired)

    revoked = _code(engine, grant_id)
    assert store.revoke_grant(engine, grant_id) is True
    assert store.load_code(engine, revoked) is None
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, revoked)
    assert store.load_code(engine, "unknown") is None
    with engine.connect() as conn:
        lifetime = conn.execute(text("SELECT round(extract(epoch FROM expires_at - now())) FROM oauth_codes "
                                     "WHERE code_hash = :h"), {"h": _sha(revoked)}).scalar_one()
    assert abs(lifetime - 300) <= 5


@pytest.mark.parametrize("replay", ["load", "exchange"])
def test_code_replay_revokes_grant(engine, replay):
    """OAuth 2.1: a code presented again after its exchange is refused and its grant revoked, so the tokens from the
    first exchange stop working. The SDK token endpoint loads the code first; a direct exchange is caught too."""
    grant_id = _grant(engine)
    code = _code(engine, grant_id)
    first = store.exchange_code(engine, code)
    assert store.verify_access(engine, first["access_token"]) is not None
    if replay == "load":
        assert store.load_code(engine, code) is None
    else:
        with pytest.raises(store.InvalidGrant):
            store.exchange_code(engine, code)
    assert store.verify_access(engine, first["access_token"]) is None
    assert store.load_refresh(engine, first["refresh_token"]) is None
    assert not _listed(engine, grant_id)
    assert store.revoke_grant(engine, grant_id) is False  # already revoked


def test_unknown_or_expired_code_does_not_revoke(engine):
    grant_id, out = _tokens(engine)
    unused = _code(engine, grant_id)
    _expire(engine, "oauth_codes", "code_hash", unused)
    assert store.load_code(engine, unused) is None
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, unused)
    assert store.load_code(engine, "unknown") is None
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, "unknown")
    assert store.verify_access(engine, out["access_token"]) is not None


def test_refresh_rotates(engine):
    grant_id, first = _tokens(engine)
    info = store.load_refresh(engine, first["refresh_token"])
    assert info["grant_id"] == grant_id and info["scopes"] == ["learner:read"]
    assert info["client_id"] == "https://client.example/meta.json"
    assert info["resource"] == resource_url(BASE, "learner") and isinstance(info["expires_at"], int)
    second = store.rotate_refresh(engine, first["refresh_token"])
    assert set(second) == {"access_token", "refresh_token", "expires_in", "scopes", "resource", "grant_id"}
    assert second["grant_id"] == grant_id
    assert second["refresh_token"] != first["refresh_token"] and second["access_token"] != first["access_token"]
    assert store.verify_access(engine, second["access_token"])["grant_id"] == grant_id
    assert store.load_refresh(engine, second["refresh_token"])["grant_id"] == grant_id
    third = store.rotate_refresh(engine, second["refresh_token"])
    assert store.verify_access(engine, third["access_token"]) is not None
    assert _listed(engine, grant_id)
    # An access token cannot be used as a refresh token, and does not trip reuse detection.
    assert store.rotate_refresh(engine, third["access_token"]) is None
    assert store.load_refresh(engine, third["access_token"]) is None
    assert store.rotate_refresh(engine, "unknown") is None
    assert _listed(engine, grant_id)


def test_expired_refresh_is_refused_without_revoking(engine):
    grant_id, out = _tokens(engine)
    _expire(engine, "oauth_tokens", "token_hash", out["refresh_token"])
    assert store.load_refresh(engine, out["refresh_token"]) is None
    assert store.rotate_refresh(engine, out["refresh_token"]) is None
    assert store.verify_access(engine, out["access_token"]) is not None


def test_refresh_reuse_revokes_grant(engine):
    grant_id, first = _tokens(engine)
    second = store.rotate_refresh(engine, first["refresh_token"])
    assert store.rotate_refresh(engine, first["refresh_token"]) is None
    assert store.verify_access(engine, second["access_token"]) is None
    assert store.load_refresh(engine, second["refresh_token"]) is None
    assert store.rotate_refresh(engine, second["refresh_token"]) is None
    assert not _listed(engine, grant_id)


def test_load_refresh_detects_reuse(engine):
    """The SDK token endpoint calls `load_refresh_token` before `exchange_refresh_token`: reuse must fire there."""
    grant_id, first = _tokens(engine)
    second = store.rotate_refresh(engine, first["refresh_token"])
    assert store.load_refresh(engine, first["refresh_token"]) is None
    assert store.verify_access(engine, second["access_token"]) is None
    assert store.load_refresh(engine, second["refresh_token"]) is None
    assert not _listed(engine, grant_id)


def test_revoke_grant_kills_tokens(engine):
    grant_id, out = _tokens(engine)
    other_id, other = _tokens(engine, server="knowledge", scopes=("kb:read",))
    assert _listed(engine, grant_id)
    assert store.revoke_grant(engine, grant_id) is True
    assert store.revoke_grant(engine, grant_id) is False
    assert store.revoke_grant(engine, uuid.uuid4()) is False
    assert store.verify_access(engine, out["access_token"]) is None
    assert store.load_refresh(engine, out["refresh_token"]) is None
    assert store.rotate_refresh(engine, out["refresh_token"]) is None
    assert not _listed(engine, grant_id)
    assert store.verify_access(engine, other["access_token"]) is not None  # other grants untouched
    assert _listed(engine, other_id)


def test_revoke_token_revokes_its_grant(engine):
    grant_id, out = _tokens(engine)
    store.revoke_token(engine, out["access_token"])
    assert store.verify_access(engine, out["access_token"]) is None
    assert store.load_refresh(engine, out["refresh_token"]) is None
    assert not _listed(engine, grant_id)
    grant_id, out = _tokens(engine)
    store.revoke_token(engine, out["refresh_token"])
    assert store.verify_access(engine, out["access_token"]) is None
    assert not _listed(engine, grant_id)
    store.revoke_token(engine, "unknown")  # does nothing


def test_access_expiry(engine):
    grant_id, out = _tokens(engine)
    _expire(engine, "oauth_tokens", "token_hash", out["access_token"])
    assert store.verify_access(engine, out["access_token"]) is None
    assert store.rotate_refresh(engine, out["refresh_token"]) is not None  # the refresh token still works


def test_verify_access_stamps_last_used_at_once_a_minute(engine):
    grant_id, out = _tokens(engine)

    def last_used():
        with engine.connect() as conn:
            return conn.execute(text("SELECT last_used_at FROM oauth_grants WHERE id = :g"),
                                {"g": grant_id}).scalar_one()

    assert last_used() is None
    store.verify_access(engine, out["access_token"])
    first = last_used()
    assert first is not None
    store.verify_access(engine, out["access_token"])
    assert last_used() == first  # within the minute: not stamped again
    with engine.begin() as conn:
        conn.execute(text("UPDATE oauth_grants SET last_used_at = now() - interval '61 seconds' WHERE id = :g"),
                     {"g": grant_id})
    stale = last_used()
    store.verify_access(engine, out["access_token"])
    assert last_used() > stale


def test_list_grants_shows_active_grants(engine):
    grant_id, out = _tokens(engine, server="web", scopes=("web:read",))
    row = next(g for g in store.list_grants(engine) if g["id"] == grant_id)
    assert row["client_id"] == "https://client.example/meta.json" and row["client_name"] == "Test client"
    assert row["resource"] == resource_url(BASE, "web") and row["scopes"] == ["web:read"]
    assert row["created_at"] is not None and "last_used_at" in row
    # A grant whose code was never exchanged and has expired has nothing left that works.
    stale = _grant(engine)
    code = _code(engine, stale)
    assert _listed(engine, stale)
    _expire(engine, "oauth_codes", "code_hash", code)
    assert not _listed(engine, stale)


def test_recreated_request_keeps_its_deadline(engine):
    params = {"redirect_uri": "https://client.example/cb", "scopes": ["kb:read"]}
    raw = store.create_request(engine, "https://client.example/meta.json", None, params)
    with engine.begin() as conn:
        conn.execute(text("UPDATE oauth_requests SET expires_at = now() + interval '42 seconds' WHERE id_hash = :h"),
                     {"h": _sha(raw)})
    taken = store.take_request(engine, raw)
    again = store.create_request(engine, taken["client_id"], taken["client_name"], taken["params"],
                                 expires_at=taken["expires_at"])
    assert store.take_request(engine, again)["expires_at"] == taken["expires_at"]
    # a deadline is only ever kept or shortened, never pushed past the 600 s lifetime
    late = store.create_request(engine, "https://client.example/meta.json", None, params,
                                expires_at=int(time.time()) + 86400)
    with engine.connect() as conn:
        lifetime = conn.execute(text("SELECT extract(epoch FROM expires_at - now()) FROM oauth_requests "
                                     "WHERE id_hash = :h"), {"h": _sha(late)}).scalar_one()
    assert lifetime <= 601
    past = store.create_request(engine, "https://client.example/meta.json", None, params,
                                expires_at=int(time.time()) - 1)
    assert store.load_request(engine, past) is None and store.take_request(engine, past) is None


def test_grant_delete_cascades(engine):
    grant_id, out = _tokens(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM oauth_grants WHERE id = :g"), {"g": grant_id})
        assert conn.execute(text("SELECT count(*) FROM oauth_tokens WHERE grant_id = :g"),
                            {"g": grant_id}).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM oauth_codes WHERE grant_id = :g"),
                            {"g": grant_id}).scalar_one() == 0


def test_request_is_single_use_and_expires(engine):
    params = {"redirect_uri": "https://client.example/cb", "redirect_uri_provided_explicitly": True,
              "code_challenge": "challenge-abc", "state": "st", "scopes": ["kb:read"],
              "resource": resource_url(BASE, "knowledge")}
    raw = store.create_request(engine, "https://client.example/meta.json", "Test client", params)
    with engine.connect() as conn:
        lifetime = conn.execute(text("SELECT round(extract(epoch FROM expires_at - now())) FROM oauth_requests "
                                     "WHERE id_hash = :h"), {"h": _sha(raw)}).scalar_one()
    assert abs(lifetime - 600) <= 5
    peeked = store.load_request(engine, raw)  # the consent page reads it without using it up
    assert peeked == {"client_id": "https://client.example/meta.json", "client_name": "Test client",
                      "params": params}
    assert store.load_request(engine, raw) == peeked
    taken = store.take_request(engine, raw)
    expires_at = taken.pop("expires_at")  # Unix seconds: a re-created request carries it forward
    assert isinstance(expires_at, int) and abs(expires_at - time.time() - 600) <= 5
    assert taken == {"client_id": "https://client.example/meta.json", "client_name": "Test client",
                     "params": params}
    assert store.take_request(engine, raw) is None

    expired = store.create_request(engine, "https://client.example/meta.json", None, params)
    _expire(engine, "oauth_requests", "id_hash", expired)
    assert store.load_request(engine, expired) is None
    assert store.take_request(engine, expired) is None
    with engine.connect() as conn:  # an expired request is deleted too
        assert conn.execute(text("SELECT count(*) FROM oauth_requests WHERE id_hash = :h"),
                            {"h": _sha(expired)}).scalar_one() == 0
    assert store.take_request(engine, "unknown") is None
    assert store.load_request(engine, "unknown") is None and store.load_request(engine, raw) is None


# ---- purging expired rows ------------------------------------------------------------------------------------------
def _sql(engine, stmt, **params):
    with engine.begin() as conn:
        conn.execute(text(stmt), params)


def _exists(engine, table, key_col, key) -> bool:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table} WHERE {key_col} = :k"), {"k": key}).scalar_one() == 1


def _token_hashes(out) -> tuple[str, str]:
    return _sha(out["access_token"]), _sha(out["refresh_token"])


def test_purge_expired_requests_codes_and_tokens(engine):
    params = {"scopes": ["kb:read"]}
    live_req = store.create_request(engine, "https://client.example/meta.json", None, params)
    dead_req = store.create_request(engine, "https://client.example/meta.json", None, params)
    _expire(engine, "oauth_requests", "id_hash", dead_req)

    grant_id, out = _tokens(engine)  # its code is used just now: kept a day for replay detection
    access, refresh = _token_hashes(out)
    with engine.connect() as conn:
        used_code = conn.execute(text("SELECT code_hash FROM oauth_codes WHERE grant_id = :g"),
                                 {"g": grant_id}).scalar_one()
    live_code = _code(engine, grant_id)
    stale_code = _code(engine, grant_id)  # expired over a day ago
    recent_code = _code(engine, grant_id)  # expired, but under a day ago
    old_used = _code(engine, grant_id)  # used over a day ago
    _sql(engine, "UPDATE oauth_codes SET expires_at = now() - interval '1 day 1 minute' WHERE code_hash = :h",
         h=_sha(stale_code))
    _sql(engine, "UPDATE oauth_codes SET expires_at = now() - interval '23 hours' WHERE code_hash = :h",
         h=_sha(recent_code))
    _sql(engine, "UPDATE oauth_codes SET used_at = now() - interval '1 day 1 minute', "
                 "expires_at = now() - interval '1 day' WHERE code_hash = :h", h=_sha(old_used))

    _, expired_out = _tokens(engine)  # an access token past its expiry
    expired_access, kept_refresh = _token_hashes(expired_out)
    _sql(engine, "UPDATE oauth_tokens SET expires_at = now() - interval '1 second' WHERE token_hash = :h",
         h=expired_access)
    # a refresh token rotated out 2 days ago: kept until its own expiry, so its reuse is still detected
    old_grant, old_out = _tokens(engine)
    rotated = store.rotate_refresh(engine, old_out["refresh_token"])
    old_rotated = _token_hashes(old_out)[1]
    _sql(engine, "UPDATE oauth_tokens SET revoked_at = now() - interval '2 days' WHERE token_hash = :h",
         h=old_rotated)
    _, dead_out = _tokens(engine)  # a rotated-out refresh token past its own expiry
    dead_rotated = _token_hashes(dead_out)[1]
    _sql(engine, "UPDATE oauth_tokens SET revoked_at = now() - interval '2 days', "
                 "expires_at = now() - interval '1 second' WHERE token_hash = :h", h=dead_rotated)

    counts = store.purge_expired(engine)
    assert set(counts) == {"requests", "codes", "tokens", "grants"}
    assert counts["requests"] >= 1 and counts["codes"] >= 2 and counts["tokens"] >= 2

    assert not _exists(engine, "oauth_requests", "id_hash", _sha(dead_req))
    assert _exists(engine, "oauth_requests", "id_hash", _sha(live_req))
    assert not _exists(engine, "oauth_codes", "code_hash", _sha(stale_code))
    assert not _exists(engine, "oauth_codes", "code_hash", _sha(old_used))
    for kept in (used_code, _sha(live_code), _sha(recent_code)):
        assert _exists(engine, "oauth_codes", "code_hash", kept)
    assert not _exists(engine, "oauth_tokens", "token_hash", expired_access)
    assert not _exists(engine, "oauth_tokens", "token_hash", dead_rotated)
    for kept in (access, refresh, kept_refresh, old_rotated):
        assert _exists(engine, "oauth_tokens", "token_hash", kept)
    # presenting the rotated-out token after the purge still revokes its grant (reuse detection)
    assert store.verify_access(engine, rotated["access_token"])["grant_id"] == old_grant
    assert store.load_refresh(engine, old_out["refresh_token"]) is None
    assert store.verify_access(engine, rotated["access_token"]) is None
    assert store.load_refresh(engine, rotated["refresh_token"]) is None
    assert not _listed(engine, old_grant)
    # the live grant and its tokens still work
    assert store.verify_access(engine, out["access_token"])["grant_id"] == grant_id
    assert store.load_refresh(engine, out["refresh_token"]) is not None
    assert _listed(engine, grant_id)
    assert store.purge_expired(engine)["requests"] == 0  # nothing left to purge of those


def test_purge_expired_grants(engine):
    def grant_row(grant_id) -> bool:
        return _exists(engine, "oauth_grants", "id", grant_id)

    old_revoked, _ = _tokens(engine)
    store.revoke_grant(engine, old_revoked)
    _sql(engine, "UPDATE oauth_grants SET revoked_at = now() - interval '31 days' WHERE id = :g", g=old_revoked)
    new_revoked, _ = _tokens(engine)
    store.revoke_grant(engine, new_revoked)
    _sql(engine, "UPDATE oauth_grants SET revoked_at = now() - interval '29 days' WHERE id = :g", g=new_revoked)

    idle = _grant(engine)  # no token or code at all, created 31 days ago and never used since
    _sql(engine, "UPDATE oauth_grants SET created_at = now() - interval '31 days' WHERE id = :g", g=idle)
    used_lately = _grant(engine)  # same age, but used 29 days ago
    _sql(engine, "UPDATE oauth_grants SET created_at = now() - interval '31 days', "
                 "last_used_at = now() - interval '29 days' WHERE id = :g", g=used_lately)
    old_but_live, out = _tokens(engine)  # old, unused for long, yet its refresh token still works
    _sql(engine, "UPDATE oauth_grants SET created_at = now() - interval '60 days', "
                 "last_used_at = now() - interval '31 days' WHERE id = :g", g=old_but_live)
    _sql(engine, "UPDATE oauth_tokens SET expires_at = now() - interval '1 second' "
                 "WHERE grant_id = :g AND kind = 'access'", g=old_but_live)
    tokens_ended, ended_out = _tokens(engine)  # every token ended over 30 days ago
    _sql(engine, "UPDATE oauth_grants SET created_at = now() - interval '61 days', "
                 "last_used_at = now() - interval '60 days' WHERE id = :g", g=tokens_ended)
    _sql(engine, "UPDATE oauth_tokens SET expires_at = now() - interval '31 days' WHERE grant_id = :g",
         g=tokens_ended)
    _sql(engine, "UPDATE oauth_codes SET used_at = now() - interval '60 days', expires_at = now() - interval '60 days' "
                 "WHERE grant_id = :g", g=tokens_ended)
    pending_code = _grant(engine)  # an unused code that still works keeps it
    _code(engine, pending_code)
    _sql(engine, "UPDATE oauth_grants SET created_at = now() - interval '31 days' WHERE id = :g", g=pending_code)
    fresh, fresh_out = _tokens(engine)

    counts = store.purge_expired(engine)
    assert counts["grants"] >= 3
    for gone in (old_revoked, idle, tokens_ended):
        assert not grant_row(gone), gone
    with engine.connect() as conn:  # their codes and tokens went with them
        assert conn.execute(text("SELECT count(*) FROM oauth_tokens WHERE grant_id IN (:a, :b)"),
                            {"a": old_revoked, "b": tokens_ended}).scalar_one() == 0
    for kept in (new_revoked, used_lately, old_but_live, pending_code, fresh):
        assert grant_row(kept), kept
    assert store.load_refresh(engine, out["refresh_token"]) is not None
    assert store.verify_access(engine, fresh_out["access_token"])["grant_id"] == fresh


def test_purge_oauth_is_a_retention_step(engine, monkeypatch, caplog):
    import asyncio
    import logging

    from backend.tutor.tutor import approvals, retention

    calls = []

    async def noop(*a, **kw):
        return 0

    for name in ("end_idle_sessions", "reenqueue_uncurated", "drop_stale_threads", "sweep", "sweep_revoked"):
        monkeypatch.setattr(retention, name, noop)
    monkeypatch.setattr(approvals, "expire_due", lambda eng: 0)

    def spy(eng):
        calls.append(eng)
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "purge_expired", spy)

    async def one_pass():
        # no runtime: the purge runs in every mode, the tables exist regardless
        task = asyncio.create_task(retention.run_forever(engine, None, None, every_s=3600))
        for _ in range(500):  # wait for the warning: the step runs in a thread, so `calls` fills before it fails
            if "purge-oauth failed" in caplog.text:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING, logger=retention.__name__):
        asyncio.run(one_pass())
    assert calls == [engine]
    assert "retention purge-oauth failed: RuntimeError" in caplog.text


# --- concurrency: real threads, outcomes that hold under any interleaving -----------------------------------

def _race(fn, n=2):
    import threading

    barrier, out = threading.Barrier(n), [None] * n

    def work(i):
        barrier.wait()
        try:
            out[i] = ("ok", fn())
        except store.InvalidGrant:
            out[i] = ("invalid", None)
        except BaseException as exc:  # keep the real error for the assertion below
            out[i] = ("error", exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert all(o is not None for o in out), "a thread did not finish"
    errors = [v for kind, v in out if kind == "error"]
    if errors:
        raise errors[0]
    return out


def test_concurrent_code_exchange_one_wins(engine):
    grant_id = _grant(engine)
    raw = _code(engine, grant_id)
    out = _race(lambda: store.exchange_code(engine, raw))
    assert sorted(kind for kind, _ in out) == ["invalid", "ok"]
    # the loser is a replay of the winner's code: it revokes the grant (or ran first and the winner then failed
    # on the revoked grant, which also leaves it revoked)
    assert not _listed(engine, grant_id)
    with pytest.raises(store.InvalidGrant):
        store.exchange_code(engine, raw)
    (kind, pair), = [o for o in out if o[0] == "ok"]
    assert store.verify_access(engine, pair["access_token"]) is None


def test_concurrent_refresh_revokes_grant(engine):
    grant_id, pair = _tokens(engine)
    out = _race(lambda: store.rotate_refresh(engine, pair["refresh_token"]))
    assert all(kind == "ok" for kind, _ in out)
    pairs = [v for _, v in out if v is not None]
    assert len(pairs) <= 1
    # P7: the row lock makes one thread rotate and the other present a rotated-out token, which revokes the grant
    assert not _listed(engine, grant_id)
    assert store.rotate_refresh(engine, pair["refresh_token"]) is None  # reuse again: still refused
    for p in pairs:
        assert store.verify_access(engine, p["access_token"]) is None
        assert store.rotate_refresh(engine, p["refresh_token"]) is None

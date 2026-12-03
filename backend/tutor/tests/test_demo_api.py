"""DEMO_MODE in the API: settings rules, the visitor-pass guard, redeem/status, the Funnel lockout key, no MCP/OAuth,
and the budget message reaching the visitor (parse and tutor turns)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.core import config, fake_llm
from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.demo import routes as demo_routes, state
from backend.tutor.settings import Settings, SettingsError, load_settings
from backend.tutor.tests.tutor_helpers import clear_memo, make_runtime, new_session, nodes, run  # noqa: F401
from backend.tutor.tutor.graph import single

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://demo-host.example.ts.net"
K8S = (FIXTURES / "roadmaps" / "kubernetes.txt").read_text()
REDEEM_REFUSED = {"error": "This link was already used or has expired."}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean(engine, monkeypatch):
    monkeypatch.setenv("FAKE_LLM_REPLIES_DIR", str(FIXTURES / "llm_replies"))

    def wipe():
        with session_scope(engine) as s:
            s.execute(text("DELETE FROM demo_state"))
            s.execute(text("DELETE FROM roadmaps"))
    wipe()
    yield
    wipe()


def _settings(tmp_path, **kw):
    values = dict(demo_mode=True, public_base_url=BASE_URL, notes_export=False, web_dist=tmp_path / "no-dist",
                  net_fixtures_dir=FIXTURES / "net", ingest_workers=0, ingest_agent=False)
    return Settings(**{**values, **kw})


@pytest.fixture
def client(engine, tmp_path):
    with TestClient(create_app(_settings(tmp_path), engine=engine), base_url=BASE_URL) as c:
        yield c


def _start(engine, budget_usd=1.0):
    with session_scope(engine) as s:
        return state.start(s, budget_usd=budget_usd, seed_slug="kubernetes", now=datetime.now(timezone.utc))


def _signed_in(client, engine, budget_usd=1.0) -> dict:
    r = client.post("/api/demo/redeem", json={"ticket": _start(engine, budget_usd)})
    assert r.status_code == 200, r.text
    return r.json()


# ---- settings ------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_owner_keys(monkeypatch):
    """The test process loads backend/.env into config; a demo refuses these two (validate)."""
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")


def test_demo_settings_validation(no_owner_keys):
    ok = {"DEMO_MODE": "true", "PUBLIC_BASE_URL": BASE_URL}
    s = load_settings(ok)
    s.validate()
    assert s.demo_mode is True and s.notes_export is False  # forced off when NOTES_EXPORT is unset
    assert load_settings({}).demo_mode is False
    with pytest.raises(SettingsError, match="DEMO_MODE=true requires PUBLIC_BASE_URL"):
        load_settings({"DEMO_MODE": "true"}).validate()
    with pytest.raises(SettingsError, match="DEMO_MODE=true.*PUBLIC_MODE"):
        load_settings({**ok, "PUBLIC_MODE": "true"}).validate()
    with pytest.raises(SettingsError, match="NOTES_EXPORT"):
        load_settings({**ok, "NOTES_EXPORT": "true"}).validate()
    with pytest.raises(SettingsError, match="NOTES_EXPORT"):
        Settings(demo_mode=True, public_base_url=BASE_URL).validate()  # notes_export defaults to True
    with pytest.raises(SettingsError, match="TRANSCRIPT_ROUTES"):
        load_settings({**ok, "TRANSCRIPT_ROUTES": "captions,gemini"}).validate()
    with pytest.raises(SettingsError, match="DEMO_MODE"):
        load_settings({"DEMO_MODE": "maybe"})


def test_demo_refuses_premium_passcode_and_gemini_key(no_owner_keys, monkeypatch):
    ok = {"DEMO_MODE": "true", "PUBLIC_BASE_URL": BASE_URL}
    load_settings(ok).validate()
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "pw123456")
    with pytest.raises(SettingsError, match="DEMO_MODE=true refuses PREMIUM_PASSCODE"):
        load_settings(ok).validate()
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "g-key")
    with pytest.raises(SettingsError, match="DEMO_MODE=true refuses GEMINI_API_KEY"):
        load_settings(ok).validate()
    load_settings({}).validate()  # outside a demo both are fine


# ---- redeem, the pass, status, health ------------------------------------------------------------------------

def test_redeem_then_api_works(client, engine):
    ticket = _start(engine)
    r = client.post("/api/demo/redeem", json={"ticket": ticket})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"pass", "ends_at", "budget_usd"} and body["budget_usd"] == 1.0
    assert datetime.fromisoformat(body["ends_at"]) > datetime.now(timezone.utc) + timedelta(minutes=44)
    pass_ = {"X-Access-Code": body["pass"]}
    assert client.get("/api/roadmaps", headers=pass_).status_code == 200
    r = client.get("/api/roadmaps")
    assert r.status_code == 401 and r.json() == {"error": "Passcode required"}
    assert client.get("/api/roadmaps", headers={"X-Access-Code": "wrong"}).status_code == 401
    st = client.get("/api/demo/status", headers=pass_)
    assert st.status_code == 200 and st.json()["active"] is True and st.json()["budget_left_usd"] == 1.0
    assert client.get("/api/demo/status").status_code == 401
    # the ticket is single use
    r = client.post("/api/demo/redeem", json={"ticket": ticket})
    assert r.status_code == 401 and r.json() == REDEEM_REFUSED


def test_redeem_without_a_demo_is_refused(client):
    r = client.post("/api/demo/redeem", json={"ticket": "anything"})
    assert r.status_code == 401 and r.json() == REDEEM_REFUSED


def test_premium_passcode_is_not_accepted(client, engine, monkeypatch):
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "pw123456")
    _signed_in(client, engine)
    assert client.get("/api/roadmaps", headers={"X-Access-Code": "pw123456"}).status_code == 401


def test_health_is_open_and_reports_demo_mode(client):
    r = client.get("/api/health", headers={"Host": "evil.example", "Origin": "https://evil.example"})
    assert r.status_code == 200 and r.json()["demo_mode"] is True


def test_wrong_host_or_origin_refused(client, engine):
    pass_ = {"X-Access-Code": _signed_in(client, engine)["pass"]}
    for headers in ({"Host": "evil.example"}, {"Host": "127.0.0.1"}, {"Origin": "https://evil.example"},
                    {"Origin": "null"}, {"Origin": "http://demo-host.example.ts.net"}):
        r = client.get("/api/roadmaps", headers={**pass_, **headers})
        assert r.status_code == 403, headers
    assert client.get("/api/roadmaps", headers={**pass_, "Origin": BASE_URL}).status_code == 200
    assert client.get("/api/roadmaps", headers={**pass_, "Host": "demo-host.example.ts.net:443"}).status_code == 200
    # redeem is open to anyone with a ticket, but only on the demo's own Host and Origin
    r = client.post("/api/demo/redeem", json={"ticket": "x"}, headers={"Host": "evil.example"})
    assert r.status_code == 403
    r = client.post("/api/demo/redeem", json={"ticket": "x"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_ended_demo_answers_410(client, engine, monkeypatch):
    body = _signed_in(client, engine)
    ends_at = datetime.fromisoformat(body["ends_at"])
    monkeypatch.setattr(demo_routes, "now", lambda: ends_at + timedelta(seconds=1))
    r = client.get("/api/roadmaps", headers={"X-Access-Code": body["pass"]})
    assert r.status_code == 410 and r.json() == {"error": "This demo has ended."}


def test_database_down_in_the_guard_is_503_not_500(client, engine, monkeypatch):
    pass_ = {"X-Access-Code": _signed_in(client, engine)["pass"]}

    def down(*a, **k):
        from sqlalchemy.exc import OperationalError
        raise OperationalError("SELECT 1", {}, Exception("down"))

    monkeypatch.setattr(state, "check_pass", down)
    r = client.get("/api/roadmaps", headers=pass_)
    assert r.status_code == 503 and r.json() == {"error": "Database unavailable"}


# ---- lockout -------------------------------------------------------------------------------------------------

def test_redeem_refusals_count_toward_lockout(client, engine):
    ticket = _start(engine)
    xff = {"X-Forwarded-For": "1.2.3.4"}
    for _ in range(5):
        r = client.post("/api/demo/redeem", json={"ticket": "bad"}, headers=xff)
        assert r.status_code == 401 and r.json() == REDEEM_REFUSED
    r = client.post("/api/demo/redeem", json={"ticket": ticket}, headers=xff)  # even the right ticket
    assert r.status_code == 429
    r = client.post("/api/demo/redeem", json={"ticket": ticket}, headers={"X-Forwarded-For": "5.6.7.8"})
    assert r.status_code == 200
    pass_ = {"X-Access-Code": r.json()["pass"]}
    assert client.get("/api/roadmaps", headers={**pass_, **xff}).status_code == 429  # one store for both
    assert client.get("/api/roadmaps", headers={**pass_, "X-Forwarded-For": "5.6.7.8"}).status_code == 200


def test_wrong_passes_count_toward_lockout_and_missing_ones_do_not(client, engine):
    xff = {"X-Forwarded-For": "1.2.3.4"}
    pass_ = {"X-Access-Code": _signed_in(client, engine)["pass"], **xff}
    for _ in range(8):  # no pass presented is not a guess
        assert client.get("/api/roadmaps", headers=xff).status_code == 401
    assert client.get("/api/roadmaps", headers=pass_).status_code == 200
    for _ in range(5):
        assert client.get("/api/roadmaps", headers={"X-Access-Code": "guess", **xff}).status_code == 401
    r = client.get("/api/roadmaps", headers=pass_)
    assert r.status_code == 429 and "15 minutes" in r.json()["error"]


def test_no_forwarded_header_means_failures_are_not_counted(client, engine):
    """Without X-Forwarded-For the key would be the TCP peer: behind Docker that is the bridge gateway, shared by
    everyone, so junk from anyone would lock the real visitor out. Refused, but never counted (R-P2-18)."""
    ticket = _start(engine)
    for _ in range(8):
        r = client.post("/api/demo/redeem", json={"ticket": "bad"})
        assert r.status_code == 401 and r.json() == REDEEM_REFUSED
    r = client.post("/api/demo/redeem", json={"ticket": ticket})
    assert r.status_code == 200
    pass_ = {"X-Access-Code": r.json()["pass"]}
    for _ in range(8):
        assert client.get("/api/roadmaps", headers={"X-Access-Code": "guess"}).status_code == 401
    assert client.get("/api/roadmaps", headers=pass_).status_code == 200
    assert demo_routes.forwarded_key([]) is None and demo_routes.forwarded_key(["  "]) is None
    assert demo_routes.forwarded_key(["1.2.3.4", "9.9.9.9, 5.5.5.5 "]) == "5.5.5.5"


def test_lockout_key_is_the_last_entry_of_the_last_header_line(client, engine):
    _start(engine)
    two_lines = [("X-Forwarded-For", "1.2.3.4"), ("X-Forwarded-For", "9.9.9.9, 5.5.5.5")]
    for _ in range(5):
        client.post("/api/demo/redeem", json={"ticket": "bad"}, headers=two_lines)
    assert client.post("/api/demo/redeem", json={"ticket": "bad"},
                       headers={"X-Forwarded-For": "5.5.5.5"}).status_code == 429
    assert client.post("/api/demo/redeem", json={"ticket": "bad"},
                       headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 401  # the first line is not the key


def test_lockout_key_uses_last_forwarded_entry(client, engine):
    _start(engine)
    for _ in range(5):
        client.post("/api/demo/redeem", json={"ticket": "bad"}, headers={"X-Forwarded-For": "9.9.9.9, 1.2.3.4"})
    assert client.post("/api/demo/redeem", json={"ticket": "bad"},
                       headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 429
    assert client.post("/api/demo/redeem", json={"ticket": "bad"},
                       headers={"X-Forwarded-For": "8.8.8.8,1.2.3.4"}).status_code == 429
    assert client.post("/api/demo/redeem", json={"ticket": "bad"},
                       headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9"}).status_code == 401
    assert client.post("/api/demo/redeem", json={"ticket": "bad"}).status_code == 401  # the peer: not locked


def test_cf_connecting_ip_is_not_trusted(client, engine):
    _start(engine)
    xff = {"X-Forwarded-For": "1.2.3.4"}
    for i in range(5):  # a new CF-Connecting-IP each time does not dodge the lockout: the key is X-Forwarded-For
        client.post("/api/demo/redeem", json={"ticket": "bad"}, headers={"CF-Connecting-IP": f"203.0.113.{i}", **xff})
    r = client.post("/api/demo/redeem", json={"ticket": "bad"}, headers={"CF-Connecting-IP": "203.0.113.99", **xff})
    assert r.status_code == 429


# ---- request size before sign-in (R-P2-19) -------------------------------------------------------------------

def test_big_bodies_are_refused_before_sign_in(client, engine):
    ticket = _start(engine)
    big = b'{"ticket": "' + b"x" * 5000 + b'"}'
    xff = {"X-Forwarded-For": "1.2.3.4", "Content-Type": "application/json"}
    for _ in range(6):  # 413, before the body is read, and not counted as a guess
        r = client.post("/api/demo/redeem", content=big, headers=xff)
        assert r.status_code == 413 and r.json() == {"error": "Request body too large."}
    r = client.post("/api/roadmaps", content=b"x" * 5000, headers=xff)  # no pass yet
    assert r.status_code == 413

    def chunks():  # no Content-Length at all: the size is unknown, so it is refused too
        yield b'{"ticket": '
        yield b'"x"}'

    assert client.post("/api/demo/redeem", content=chunks(), headers=xff).status_code == 413
    r = client.post("/api/demo/redeem", json={"ticket": ticket}, headers=xff)
    assert r.status_code == 200  # never locked out by the big ones
    pass_ = {"X-Access-Code": r.json()["pass"]}
    source = K8S * 2
    assert len(source.encode()) > 4096
    r = client.post("/api/roadmaps", json={"slug": "k8s", "title": "K8s", "source_text": source}, headers=pass_)
    assert r.status_code == 201, r.text  # signed in: big bodies are fine


def test_lockout_store_is_bounded():
    lock = demo_routes.Lockout(max_keys=3)
    for i in range(10):
        lock.fail(f"k{i}", now=1000.0 + i)
    assert len(lock._failures) <= 3
    assert not lock.locked("k0", now=1000.0)


# ---- no MCP, no OAuth ----------------------------------------------------------------------------------------

def test_no_mcp_or_oauth_routes_in_demo(client, engine):
    pass_ = {"X-Access-Code": _signed_in(client, engine)["pass"]}
    for path in ("/mcp/knowledge/", "/mcp/knowledge", "/mcp/learner/", "/.well-known/oauth-authorization-server",
                 "/.well-known/oauth-protected-resource/mcp/knowledge", "/oauth/register", "/oauth/authorize",
                 "/oauth/token"):
        assert client.get(path).status_code == 404, path
        assert client.post(path, json={}).status_code in (404, 405), path
    assert client.get("/api/oauth/grants", headers=pass_).status_code == 404


def test_spa_stays_open(engine, tmp_path):
    (tmp_path / "index.html").write_text("<h1>app</h1>")
    with TestClient(create_app(_settings(tmp_path, web_dist=tmp_path), engine=engine), base_url=BASE_URL) as c:
        assert c.get("/").text == "<h1>app</h1>"
        assert c.get("/mcp/knowledge/").status_code == 404


# ---- the budget message --------------------------------------------------------------------------------------

def test_budget_message_reaches_the_client(client, engine, monkeypatch):
    """A request admitted just before the money ran out: its model call is refused with the budget message."""
    pass_ = {"X-Access-Code": _signed_in(client, engine, budget_usd=0.10)["pass"]}
    r = client.post("/api/roadmaps", json={"slug": "k8s", "title": "K8s", "source_text": K8S}, headers=pass_)
    assert r.status_code == 201, r.text
    state.record_spend(engine, 0.10)
    monkeypatch.setattr(state, "check_pass", lambda *a: "ok")  # the guard let it in before the spend landed
    n = len(fake_llm.requests)
    r = client.post("/api/roadmaps/k8s/parse", headers=pass_)
    assert r.status_code == 503 and "This demo's budget is used up." in r.text
    assert r.json() == {"error": "This demo's budget is used up."}
    assert len(fake_llm.requests) == n  # refused before any model call


def test_budget_used_up_ends_the_demo_for_every_request(client, engine):
    pass_ = {"X-Access-Code": _signed_in(client, engine, budget_usd=0.10)["pass"]}
    st = client.get("/api/demo/status", headers=pass_).json()
    assert st["ended"] is False and datetime.fromisoformat(st["now"]).tzinfo is not None
    state.record_spend(engine, 0.10)
    for method, path in (("GET", "/api/roadmaps"), ("GET", "/api/demo/status"), ("POST", "/api/roadmaps")):
        r = client.request(method, path, headers=pass_, json={} if method == "POST" else None)
        assert r.status_code == 410 and r.json() == {"error": "This demo has ended."}, path


def test_second_roadmap_is_refused_with_the_demo_message(client, engine):
    pass_ = {"X-Access-Code": _signed_in(client, engine)["pass"]}
    assert client.post("/api/roadmaps", json={"slug": "one", "title": "One", "source_text": "x"},
                       headers=pass_).status_code == 201
    r = client.post("/api/roadmaps", json={"slug": "two", "title": "Two", "source_text": "x"}, headers=pass_)
    assert r.status_code == 422 and r.json() == {"error": "A demo can add one new roadmap."}


def test_lifespan_installs_the_gate_and_removes_it(engine, tmp_path, monkeypatch):
    from backend.core import trace
    monkeypatch.setattr(trace, "span_cost", lambda attrs: 0.10)
    _start(engine, budget_usd=0.10)
    with TestClient(create_app(_settings(tmp_path), engine=engine), base_url=BASE_URL):
        with trace.Trace().span("x", kind="llm"):
            pass
        with pytest.raises(state.BudgetUsedUp):
            with trace.Trace().span("y", kind="llm"):
                pass
    with trace.Trace().span("z", kind="llm"):  # removed at shutdown
        pass


# ---- tutor turns (R-P2-1, R-P2-5) ----------------------------------------------------------------------------

def _recording_teacher(calls, exc=None):
    def add(builder, deps):
        async def teacher(st):
            calls.append(1)
            if exc is not None:
                raise exc
            return {}

        return single(builder, "teacher", teacher)

    return add


@pytest.mark.anyio
async def test_spent_budget_refuses_a_tutor_turn_before_it_starts(engine, clear_memo, tmp_path):  # noqa: F811
    sid = new_session(engine)
    _start(engine, budget_usd=0.10)
    state.record_spend(engine, 0.10)
    calls = []
    rt = make_runtime(engine, {"teacher": _recording_teacher(calls)}, settings=_settings(tmp_path))
    n = len(fake_llm.requests)
    events = await run(rt, sid, {"action": "continue"})
    assert events[-2] == {"type": "error", "message": "This demo's budget is used up."}
    assert events[-1]["type"] == "done" and nodes(events) == [] and calls == []
    assert len(fake_llm.requests) == n


@pytest.mark.anyio
async def test_budget_used_up_inside_a_turn_shows_the_budget_message(engine, clear_memo):  # noqa: F811
    calls = []
    rt = make_runtime(engine, {"teacher": _recording_teacher(calls, state.BudgetUsedUp())})
    events = await run(rt, new_session(engine), {"action": "continue"})
    assert calls == [1]
    assert events[-2] == {"type": "error", "message": "This demo's budget is used up."}
    assert events[-1]["type"] == "done"

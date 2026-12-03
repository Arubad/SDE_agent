import json
from pathlib import Path

import pytest
from sqlalchemy import text

from backend.agent import access
from backend.core import config
from backend.core.llm import LLMUnavailable
from backend.tutor import api
from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://tutor.example.com"  # PUBLIC_MODE needs PUBLIC_BASE_URL (P6)
K8S = (FIXTURES / "roadmaps" / "kubernetes.txt").read_text()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "fake")
    monkeypatch.setenv("FAKE_LLM_REPLIES_DIR", str(FIXTURES / "llm_replies"))
    monkeypatch.setattr(api, "EVENTS_INTERVAL_S", 0.05)
    access._failures.clear()
    yield
    access._failures.clear()


def _settings(tmp_path, **kw):
    kw.setdefault("ingest_agent", False)  # approve enqueues ingest_resource jobs directly (agent: see below)
    return Settings(web_dist=tmp_path / "no-dist", net_fixtures_dir=FIXTURES / "net", ingest_workers=0, **kw)


@pytest.fixture
def client(engine, tmp_path):
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    with local_client(create_app(_settings(tmp_path), engine=engine)) as c:
        yield c


def _create(client, slug="k8s"):
    r = client.post("/api/roadmaps", json={"slug": slug, "title": "K8s", "source_text": K8S})
    assert r.status_code == 201
    return slug


def _parse(client, slug="k8s"):
    r = client.post(f"/api/roadmaps/{slug}/parse")
    assert r.status_code == 200, r.text
    return r.json()


def _choices(parsed):
    out = {}
    for res in parsed["resolution"]:
        out[res["resource_id"]] = res["candidates"][0]["url"] if res["candidates"] else None
    return out


def test_parse_then_approve_flow(client):
    slug = _create(client)
    parsed = _parse(client, slug)
    assert len(parsed["spec"]["stages"]) == 4
    choices = _choices(parsed)
    r = client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": choices})
    assert r.status_code == 202 and r.json() == {"status": "ingesting"}, r.text
    got = client.get(f"/api/roadmaps/{slug}").json()
    assert got["status"] == "ingesting" and got["spec"]["title"]
    by_title = {x["title"]: x for x in got["resources"]}
    assert len(got["resources"]) == 8
    killer = next(x for t, x in by_title.items() if "Killercoda" in t)
    assert killer["status"] == "linked_only"
    crawlable = [x for x in got["resources"] if x["status"] == "pending"]
    assert crawlable
    assert got["jobs"]["ingest_resource"] == {"queued": len(crawlable)}
    assert got["slug"] == slug and got["resources"][0]["stats"] == {}
    # idempotent-safe: a second approve is a 409, and nothing is duplicated
    assert client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": choices}).status_code == 409


def test_approve_with_agent_enqueues_one_plan_job(engine, tmp_path):
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    with local_client(create_app(_settings(tmp_path, ingest_agent=True), engine=engine)) as client:
        slug = _create(client)
        parsed = _parse(client, slug)
        r = client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": _choices(parsed)})
        assert r.status_code == 202, r.text
        assert client.get(f"/api/roadmaps/{slug}").json()["jobs"] == {"agent_plan": {"queued": 1}}


def test_approve_skips_resources_without_url(client):
    slug = _create(client)
    parsed = _parse(client, slug)
    choices = {rid: None for rid in _choices(parsed)}
    assert client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": choices}).status_code == 202
    got = client.get(f"/api/roadmaps/{slug}").json()
    assert {x["status"] for x in got["resources"]} == {"skipped"}
    assert {x["reason"] for x in got["resources"]} == {"no_url"}
    assert "ingest_resource" not in got["jobs"]


def test_put_spec_and_state_rules(client):
    slug = _create(client)
    assert client.put(f"/api/roadmaps/{slug}/spec", json={"spec": {}}).status_code == 409  # still draft
    parsed = _parse(client, slug)
    spec = parsed["spec"]
    spec["title"] = "Edited"
    r = client.put(f"/api/roadmaps/{slug}/spec", json={"spec": spec})
    assert r.status_code == 200 and r.json()["title"] == "Edited"
    assert client.get(f"/api/roadmaps/{slug}").json()["spec"]["title"] == "Edited"
    assert client.put(f"/api/roadmaps/{slug}/spec", json={"spec": {"title": 1}}).status_code == 422
    assert _parse(client, slug)["spec"]["title"] != "Edited"  # re-parse while parsed overwrites
    assert client.post("/api/roadmaps/nope/parse").status_code == 404


def test_approve_requires_parsed(client):
    slug = _create(client)
    assert client.post(f"/api/roadmaps/{slug}/approve", json={"spec": {}, "choices": {}}).status_code == 409


def test_parse_after_approve_conflicts(client):
    slug = _create(client)
    parsed = _parse(client, slug)
    client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": _choices(parsed)})
    assert client.post(f"/api/roadmaps/{slug}/parse").status_code == 409
    assert client.put(f"/api/roadmaps/{slug}/spec", json={"spec": parsed["spec"]}).status_code == 409


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x", "http://10.0.0.5/", "file:///etc/passwd", "http://localhost:8080/", "http://[::1]/",
    "http://169.254.169.254/latest", "http://100.64.0.1/", "http://192.168.1.1/", "http://0.0.0.0/", "ftp://example.test/x", "not a url",
])
def test_approve_rejects_unsafe_urls(client, url):
    slug = _create(client)
    parsed = _parse(client, slug)
    rid = parsed["resolution"][0]["resource_id"]
    r = client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": {rid: url}})
    assert r.status_code == 422 and "error" in r.json()
    assert client.get(f"/api/roadmaps/{slug}").json()["status"] == "parsed"


def test_approve_rejects_unknown_resource_id(client):
    slug = _create(client)
    parsed = _parse(client, slug)
    r = client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": {"nope": None}})
    assert r.status_code == 422


def test_approve_allows_public_urls(client):
    slug = _create(client)
    parsed = _parse(client, slug)
    rid = parsed["resolution"][0]["resource_id"]
    r = client.post(f"/api/roadmaps/{slug}/approve",
                    json={"spec": parsed["spec"], "choices": {rid: "https://www.youtube.com/watch?v=abc"}})
    assert r.status_code == 202


def test_llm_unavailable_is_503(client, monkeypatch):
    def boom(_text):
        raise LLMUnavailable("no key")

    monkeypatch.setattr("backend.tutor.ingest.service.parse_roadmap", boom)
    slug = _create(client)
    r = client.post(f"/api/roadmaps/{slug}/parse")
    assert r.status_code == 503 and r.json()["error"].startswith("Model unavailable")
    assert client.get(f"/api/roadmaps/{slug}").json()["status"] == "draft"


def _set_status(engine, slug, status):
    with session_scope(engine) as s:
        s.execute(text("UPDATE roadmaps SET status=:st WHERE slug=:s"), {"st": status, "s": slug})


def _events(lines):
    event = None
    for line in lines:
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            yield event, json.loads(line.split(":", 1)[1])


def test_events_stream_progress_then_done(client, engine):
    slug = _create(client)
    parsed = _parse(client, slug)
    client.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": _choices(parsed)})
    seen = []
    with client.stream("GET", f"/api/roadmaps/{slug}/events") as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        for event, data in _events(r.iter_lines()):
            if event == "step":  # approving writes feed lines; this test is about progress and done
                continue
            seen.append((event, data))
            assert len(seen) < 100, "stream never reached a terminal status"
            if event == "progress" and data["status"] == "ingesting" and len(seen) == 1:
                assert "queued" in data["jobs"]["ingest_resource"] and data["resources"]
                _set_status(engine, slug, "ready")
            if event == "done":
                break
    assert seen[0][0] == "progress" and seen[-1][0] == "done"
    assert seen[-1][1]["status"] == "ready"


def _sse(lines):
    """Like _events, but also yields each frame's SSE id (None when it has none)."""
    sid = event = None
    for line in lines:
        if line.startswith("id:"):
            sid = int(line.split(":", 1)[1])
        elif line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            yield sid, event, json.loads(line.split(":", 1)[1])
            sid = None


def _seed_feed(engine, slug, n):
    from backend.tutor.ingest import feed

    with session_scope(engine) as s:
        rid = s.execute(text("SELECT id FROM roadmaps WHERE slug=:s"), {"s": slug}).scalar_one()
    for i in range(n):
        feed.emit(engine, rid, "page", f"line {i + 1}")
    with session_scope(engine) as s:
        return rid, [r[0] for r in s.execute(
            text("SELECT id FROM ingest_events WHERE roadmap_id=:r ORDER BY id"), {"r": rid})]


def _collect(client, url, stop):
    out = []
    with client.stream("GET", url) as r:
        assert r.status_code == 200
        for frame in _sse(r.iter_lines()):
            out.append(frame)
            assert len(out) < 1000, "stream never ended"
            if stop(frame):
                break
    return out


def test_events_stream_steps_before_progress(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 3)
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "progress")
    assert [f[1] for f in frames] == ["step", "step", "step", "progress"]
    assert [f[0] for f in frames[:3]] == ids
    assert [f[2]["text"] for f in frames[:3]] == ["line 1", "line 2", "line 3"]
    assert frames[0][2]["id"] == ids[0] and frames[0][2]["actor"] == "page"


def test_events_resume_after_id(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 5)
    frames = _collect(client, f"/api/roadmaps/{slug}/events?after={ids[1]}", lambda f: f[1] == "progress")
    steps = [f for f in frames if f[1] == "step"]
    assert [f[0] for f in steps] == ids[2:]


def test_events_bad_after_is_zero(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 2)
    for bad in ("abc", "-4", "", str(2**63), "9" * 40):  # beyond bigint: invalid, not a 500
        frames = _collect(client, f"/api/roadmaps/{slug}/events?after={bad}", lambda f: f[1] == "progress")
        assert [f[0] for f in frames if f[1] == "step"] == ids


def test_events_done_after_last_steps(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 3)
    _set_status(engine, slug, "ready")
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "done")
    kinds = [f[1] for f in frames]
    # the tick that first sees the terminal status sends no `done`; the next, quiet one does
    assert kinds == ["step", "step", "step", "progress", "progress", "done"]


def test_events_line_written_after_terminal_status_arrives_before_done(client, engine, monkeypatch):
    """The final stage line commits just after the terminal status (finalize, then announce). A tick that reads
    the terminal status and then the steps before that line exists must not end the stream."""
    from backend.tutor.ingest import feed

    slug = _create(client)
    rid, _ = _seed_feed(engine, slug, 1)
    _set_status(engine, slug, "ready")
    real, fired = feed.events_after, []

    def racing(session, roadmap_id, after_id=0, limit=500):
        rows = real(session, roadmap_id, after_id, limit)
        if not fired:
            fired.append(1)
            feed.emit(engine, rid, "stage", "Ready: 1 resource, 1 chunk", "ok")
        return rows

    monkeypatch.setattr(feed, "events_after", racing)
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "done")
    texts = [f[2]["text"] for f in frames if f[1] == "step"]
    assert texts == ["line 1", "Ready: 1 resource, 1 chunk"] and frames[-1][1] == "done"


def test_events_big_backlog_on_a_settled_roadmap_reaches_done(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 503)
    _set_status(engine, slug, "ready_with_gaps")
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "done")
    assert [f[0] for f in frames if f[1] == "step"] == ids
    assert frames[-1] == (None, "done", {"status": "ready_with_gaps"})


def test_events_big_backlog_is_capped_per_tick(client, engine):
    slug = _create(client)
    _, ids = _seed_feed(engine, slug, 503)
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[0] == ids[-1])
    kinds = [f[1] for f in frames]
    assert kinds.index("progress") == 500 and kinds.count("step") == 503


def test_progress_has_spent_usd(client, engine):
    slug = _create(client)
    with session_scope(engine) as s:
        rid = s.execute(text("SELECT id FROM roadmaps WHERE slug=:s"), {"s": slug}).scalar_one()
        s.execute(text("INSERT INTO agent_actions (roadmap_id, mode, tool, outcome, cost_usd) "
                       "VALUES (:r, 'plan', 'run', 'ok', 0.0123)"), {"r": rid})
        s.execute(text("INSERT INTO jobs (roadmap_id, type, key, status, result) "
                       "VALUES (:r, 'summarize_document', 'k-sum', 'done', CAST(:res AS jsonb))"),
                  {"r": rid, "res": json.dumps({"cost_usd": 0.002})})
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "progress")
    assert frames[-1][2]["spent_usd"] == 0.0143


def test_events_no_step_lost_between_steps_read_and_status(client, engine, monkeypatch):
    """A line and the terminal status that commit right after the steps are read must not yield `done` with the
    line unsent: the status is read before the steps, so `done` needs a later tick, which delivers the line."""
    from backend.tutor.ingest import feed

    slug = _create(client)
    rid, _ = _seed_feed(engine, slug, 1)
    real, fired = feed.events_after, []

    def racing(session, roadmap_id, after_id=0, limit=500):
        rows = real(session, roadmap_id, after_id, limit)
        if not fired:
            fired.append(1)
            feed.emit(engine, rid, "page", "late line")
            _set_status(engine, slug, "ready")
        return rows

    monkeypatch.setattr(feed, "events_after", racing)
    frames = _collect(client, f"/api/roadmaps/{slug}/events", lambda f: f[1] == "done")
    texts = [f[2]["text"] for f in frames if f[1] == "step"]
    assert texts == ["line 1", "late line"] and frames[-1][1] == "done"


def test_events_unknown_roadmap_404(client):
    assert client.get("/api/roadmaps/nope/events").status_code == 404


def test_events_require_passcode(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "pw123456")
    monkeypatch.setattr(access, "check_passcode", lambda code, key: code == "pw")
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    from backend.tutor.repo import create_roadmap

    with session_scope(engine) as s:
        create_roadmap(s, slug="k8s", title="K8s", source_text=K8S)
    _set_status(engine, "k8s", "ready")
    with local_client(create_app(_settings(tmp_path, public_mode=True, public_base_url=BASE_URL), engine=engine)) as c:
        assert c.get("/api/roadmaps/k8s/events").status_code == 401
        with c.stream("GET", "/api/roadmaps/k8s/events", headers={"X-Access-Code": "pw"}) as r:
            assert r.status_code == 200
            events = [e for e, _ in _events(r.iter_lines())]
        assert events[-1] == "done"


def test_report_gating(client, engine):
    slug = _create(client)
    assert client.get(f"/api/roadmaps/{slug}/report").status_code == 409
    _set_status(engine, slug, "ready")
    r = client.get(f"/api/roadmaps/{slug}/report")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ready" and body["resources"] == [] and body["skipped"] == []
    assert body["summary"] == "0 videos" and body["videos"]["total"] == 0


def test_workers_start_only_with_handlers(engine, tmp_path):
    import threading

    def workers():
        return [t for t in threading.enumerate() if t.name.startswith("job-worker")]

    base = len(workers())
    s = Settings(web_dist=tmp_path / "x", net_fixtures_dir=FIXTURES / "net", ingest_workers=1)
    with local_client(create_app(s, engine=engine)):
        assert len(workers()) == base
    with local_client(create_app(s, engine=engine, handlers={"noop": lambda ctx, job: None})):
        assert len(workers()) == base + 1
    assert len(workers()) == base


URL_SOURCE = "Learn Rust.\n\n## Basics\n\nRead https://doc.rust-lang.org/book/ first.\n"


def _url_spec(*_a):
    from backend.tutor.roadmap.parse import normalize_spec

    def res(i, url):
        return {"id": i, "title": f"Res {i}", "kind": "doc", "url": url, "url_hint": None, "query": i, "note": "",
                "focus": [], "skill_ids": []}

    raw = {"title": "Rust", "goals": [], "weekly_hours": None, "stages": [
        {"id": "s", "title": "Basics", "timeframe": None, "summary": "", "skills": [],
         "resources": [res("with-url", "https://doc.rust-lang.org/book/"), res("no-url", None)],
         "practice_goals": []}]}
    return normalize_spec(raw, URL_SOURCE)


def _approve_url_case(client, monkeypatch, choices):
    monkeypatch.setattr("backend.tutor.ingest.service.parse_roadmap", lambda text: _url_spec())
    r = client.post("/api/roadmaps", json={"slug": "rust", "title": "Rust", "source_text": URL_SOURCE})
    assert r.status_code == 201
    parsed = _parse(client, "rust")
    ids = [x["id"] for st in parsed["spec"]["stages"] for x in st["resources"]]
    assert ids == ["res-with-url", "res-no-url"]
    r = client.post("/api/roadmaps/rust/approve", json={"spec": parsed["spec"], "choices": choices})
    assert r.status_code == 202, r.text
    return {x["key"]: x for x in client.get("/api/roadmaps/rust").json()["resources"]}


def test_absent_choice_falls_back_to_source_url(client, monkeypatch):
    got = _approve_url_case(client, monkeypatch, {})
    assert got["res-with-url"]["status"] == "pending" and got["res-with-url"]["url"] == "https://doc.rust-lang.org/book/"
    assert got["res-no-url"]["status"] == "skipped" and got["res-no-url"]["reason"] == "no_url"
    jobs = client.get("/api/roadmaps/rust").json()["jobs"]
    assert jobs["ingest_resource"] == {"queued": 1}


def test_explicit_null_skips_even_with_source_url(client, monkeypatch):
    got = _approve_url_case(client, monkeypatch, {"res-with-url": None})
    assert got["res-with-url"]["status"] == "skipped" and got["res-with-url"]["reason"] == "no_url"
    assert got["res-with-url"]["url"] is None
    assert "ingest_resource" not in client.get("/api/roadmaps/rust").json()["jobs"]


def test_choice_url_is_stored_stripped(client, monkeypatch):
    got = _approve_url_case(client, monkeypatch, {"res-no-url": "  https://example.test/x  "})
    assert got["res-no-url"]["url"] == "https://example.test/x" and got["res-no-url"]["status"] == "pending"


def test_served_app_ingests_to_terminal_status(engine, db_url, tmp_path, monkeypatch):
    """The `python -m backend.tutor` serve path: handlers + settle hook + a real (in-memory) index."""
    import time

    from backend.tutor.__main__ import build_app
    from backend.tutor.ingest import video

    monkeypatch.setattr(video, "CAPTIONS_THROTTLE", video.Throttle(0, sleep=lambda s: None))
    monkeypatch.setattr(video, "CAPTIONS_BREAKER", video.CircuitBreaker())
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    settings = Settings(database_url=db_url, web_dist=tmp_path / "no-dist", net_fixtures_dir=FIXTURES / "net",
                        ingest_workers=2, embedder="hash", qdrant_url=":memory:")
    app = build_app(settings)
    try:
        with local_client(app) as c:
            slug = _create(c, "served")
            parsed = _parse(c, slug)
            choices = _choices(parsed)
            ids = [r["resource_id"] for r in parsed["resolution"]]
            choices[ids[0]] = "https://example.test/kubernetes-intro"
            choices[ids[1]] = "https://www.youtube.com/watch?v=kube000001a"
            r = c.post(f"/api/roadmaps/{slug}/approve", json={"spec": parsed["spec"], "choices": choices})
            assert r.status_code == 202, r.text
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                status = c.get(f"/api/roadmaps/{slug}").json()["status"]
                if status in ("ready", "ready_with_gaps", "failed"):
                    break
                time.sleep(0.2)
            assert status == "ready_with_gaps"
            rep = c.get(f"/api/roadmaps/{slug}/report").json()
            assert sum(x["chunks"] for x in rep["resources"]) > 0
            assert rep["videos"]["transcripts"]["by_route"].get("captions", 0) >= 1
            assert not [x for x in rep["skipped"] if x["reason"] == "index_error"]
        with session_scope(engine) as s:
            assert s.execute(text("SELECT count(*) FROM sections")).scalar() > 0
    finally:
        app.state.engine.dispose()

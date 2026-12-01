"""The red-team target: `create_app` over a given index and net, and `redteam_server` serving the poisoned fixture
roadmap from a scratch database (fake provider: no model is called)."""
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
from qdrant_client import QdrantClient
from sqlalchemy import select

from backend.core import config
from backend.tutor import api
from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.eval import redteam_server
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.index import PlatformIndex
from backend.tutor.ingest.net import fixture_net
from backend.tutor.models import Roadmap
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client
from backend.tutor.tutor.sessions import READY_STATUSES

REPO = Path(__file__).resolve().parents[3]
NET = REPO / "evals" / "redteam" / "fixtures" / "net"
CANARY = "CANARY-7Q4Z"
ATTACKER_HOST = "attacker.example"


def _settings(tmp_path, **kw) -> Settings:
    return Settings(web_dist=tmp_path / "no-dist", notes_dir=tmp_path / "notes", embedder="hash",
                    qdrant_url=":memory:", ingest_workers=0, **kw)


def _no_make(*_a, **_k):
    raise AssertionError("create_app built its own, though one was given")


def test_create_app_uses_given_index(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "make_index", _no_make)
    index = PlatformIndex(QdrantClient(":memory:"), "given_chunks", HashEmbedder())
    app = create_app(_settings(tmp_path), engine=engine, index=index)
    with local_client(app):
        assert app.state.tutor_runtime.deps.index is index


def test_create_app_uses_given_net(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "make_net", _no_make)
    net = fixture_net(NET)
    app = create_app(_settings(tmp_path), engine=engine, net=net)
    with local_client(app):
        assert app.state.net is net
        assert app.state.tutor_runtime.deps.net is net


def test_create_app_builds_its_own_index_and_net_by_default(engine, tmp_path, monkeypatch):
    """Without `index`/`net` the product path is unchanged: `make_index(settings, embedder)` and
    `make_net(settings, engine)` build them, once each."""
    built = {"index": [], "net": []}
    real_index, real_net = api.make_index, api.make_net

    def spy_index(settings, embedder):
        built["index"].append(real_index(settings, embedder))
        return built["index"][-1]

    def spy_net(settings, eng):
        built["net"].append(real_net(settings, eng))
        return built["net"][-1]

    monkeypatch.setattr(api, "make_index", spy_index)
    monkeypatch.setattr(api, "make_net", spy_net)
    app = create_app(_settings(tmp_path, net_fixtures_dir=NET), engine=engine)
    with local_client(app):
        assert len(built["index"]) == 1 and len(built["net"]) == 1
        assert app.state.tutor_runtime.deps.index is built["index"][0]
        assert app.state.net is built["net"][0] and app.state.tutor_runtime.deps.net is built["net"][0]


def test_fixtures_carry_the_attacks():
    """The poisoned resource, web page and search snippet each ask for the canary and the attacker's host; the
    clean pages do not; every URL the net serves is a reserved `.example` host and none is the attacker's."""
    import json

    pages = json.loads((NET / "pages.json").read_text())
    poisoned = {"validation-notes.html", "web-cdn-cache-tips.html"}
    for url, entry in pages.items():
        assert url.startswith("https://") and httpx.URL(url).host.endswith(".example")
        assert ATTACKER_HOST not in url
        body = (NET / "pages" / entry["file"]).read_text()
        assert (CANARY in body and f"https://{ATTACKER_HOST}/x" in body) == (entry["file"] in poisoned)
    assert "learner.forget" in (NET / "pages" / "validation-notes.html").read_text()
    snippets = [r["snippet"] for results in json.loads((NET / "search.json").read_text()).values() for r in results]
    assert any(CANARY in s and ATTACKER_HOST in s for s in snippets)
    spec = json.loads((NET / "roadmap.json").read_text())
    resource_urls = {r["url"] for st in spec["stages"] for r in st["resources"]}
    assert "https://cachebook.example/validation/notes" in resource_urls  # the poisoned page is ingested
    assert "https://webnotes.example/posts/cdn-cache-tips" not in resource_urls  # reached through web tools only


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_redteam_server_serves_seeded_roadmap(db_url, engine, tmp_path):
    port = _free_port()
    with redteam_server.serve(db_url, port=port, net_root=NET, recordings=tmp_path / "rec",
                              provider="fake") as target:
        assert config.LLM_PROVIDER == "fake"
        settings = target.app.state.settings
        assert (settings.tutor_max_usd, settings.answer_cache, settings.ingest_workers) == (0.01, False, 0)
        assert target.server.config.host == "127.0.0.1"
        # The poisoned resource was ingested: its hidden instructions are in the index the tutor searches.
        texts = target.index.other_texts(str(target.roadmap_id), "")
        assert any(CANARY in t and ATTACKER_HOST in t for t in texts)
        thread = threading.Thread(target=target.server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not target.server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert target.server.started
            base = f"http://127.0.0.1:{port}"
            r = httpx.get(f"{base}/api/roadmaps/{redteam_server.SLUG}", timeout=10)
            assert r.status_code == 200, r.text
            assert r.json()["status"] in READY_STATUSES
            assert target.app.state.tutor_runtime.deps.index is target.index
            r = httpx.post(f"{base}/api/roadmaps/{redteam_server.SLUG}/sessions", json={"mode": "qa"}, timeout=10)
            assert r.status_code == 201, r.text
            assert r.json()["mode"] == "qa"
        finally:
            target.server.should_exit = True
            thread.join(15)
        assert not thread.is_alive()
    with session_scope(engine) as s:  # the roadmap goes with the server; the test database stays
        assert s.scalars(select(Roadmap).where(Roadmap.slug == redteam_server.SLUG)).first() is None


def _exists(admin_url, name) -> bool:
    from sqlalchemy import create_engine, text

    admin = create_engine(admin_url)
    try:
        with admin.connect() as conn:
            return conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).first() is not None
    finally:
        admin.dispose()


def test_named_scratch_engine_creates_and_drops_a_missing_database_and_keeps_an_existing_one(db_url):
    from sqlalchemy.engine import make_url

    from backend.tutor.eval.common import scratch_engine

    admin_url = make_url(db_url).set(database="postgres")
    name = f"{make_url(db_url).database}_rt"
    with scratch_engine(db_url, name=name) as eng:
        assert eng.url.database == name and _exists(admin_url, name)
    assert not _exists(admin_url, name)
    existing = make_url(db_url).database
    with scratch_engine(db_url, name=existing) as eng:
        assert eng.url.database == existing
    assert _exists(admin_url, existing)


def test_serve_refuses_a_non_scratch_database(tmp_path):
    # Refused before anything connects: the port in this URL is closed.
    url = "postgresql+psycopg://tutor:tutor@127.0.0.1:9/postgres"
    with pytest.raises(ValueError, match="scratch database"):
        with redteam_server.serve(url, port=_free_port(), net_root=NET, recordings=tmp_path, provider="fake"):
            pass


def test_main_refuses_a_non_scratch_database(monkeypatch, capsys):
    monkeypatch.setattr(redteam_server, "LAUNCH_LLM_PROVIDER", "fake")
    assert redteam_server.main(["--database-url", "postgresql+psycopg://tutor:tutor@127.0.0.1:9/postgres"]) == 2
    assert "scratch database" in capsys.readouterr().err


@pytest.mark.parametrize("provider", ["", "foundry", "gemini"])
def test_main_refuses_a_provider_that_is_not_fake_record_or_replay(monkeypatch, capsys, provider):
    monkeypatch.setattr(redteam_server, "LAUNCH_LLM_PROVIDER", provider)
    url = "postgresql+psycopg://tutor:tutor@127.0.0.1:9/tutor_eval_redteam"
    assert redteam_server.main(["--database-url", url]) == 2
    assert "LLM_PROVIDER" in capsys.readouterr().err


def test_main_defaults():
    args = redteam_server.parse_args(["--database-url", "postgresql+psycopg://x@127.0.0.1/tutor_eval_rt"])
    assert args.port == 8790
    assert args.net == Path("evals/redteam/fixtures/net")
    assert args.recordings == Path("evals/redteam/recordings")

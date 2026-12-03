import gzip
import io
import json
import uuid

import pytest
from qdrant_client import QdrantClient
from sqlalchemy import delete, select, text

from backend.core import config
from backend.tutor.__main__ import main
from backend.tutor.db import session_scope
from backend.tutor.demo import seed
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.index import PlatformIndex, index_document
from backend.tutor.models import Document, LearnerFact, Resource, Roadmap, Section, TutorSession
from backend.tutor.repo import create_roadmap

BODY = ("# Pods\n\nA pod runs containers.\n\n## Probes\n\n"
        + " ".join(f"Probe sentence {i} checks container health." for i in range(30))
        + "\n\n## Limits\n\n" + " ".join(f"Limit rule {i} caps memory and cpu use." for i in range(30)))


@pytest.fixture(autouse=True)
def demo_config(monkeypatch):
    """The test process loads backend/.env into config. A demo refuses PREMIUM_PASSCODE and GEMINI_API_KEY, and
    `demo start` needs a priced Haiku model."""
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "HAIKU_MODEL", "claude-haiku-5-5")


@pytest.fixture
def clean(engine):
    def wipe():
        with session_scope(engine) as s:
            s.execute(text("DELETE FROM tutor_sessions"))
            s.execute(text("DELETE FROM learner_facts"))
            s.execute(text("DELETE FROM demo_state"))
            s.execute(delete(Roadmap))
    wipe()
    yield
    wipe()


def _index():
    return PlatformIndex(QdrantClient(":memory:"), "seed_test", HashEmbedder())


def _build(engine, index, slug="kubernetes"):
    with session_scope(engine) as s:
        rm = create_roadmap(s, slug=slug, title="Kubernetes", source_text="src")
        rm.spec = {"title": "K", "stages": [{"id": "s1"}]}
        rm.status = "ready"
        r1 = Resource(roadmap_id=rm.id, key="r1", stage_id="s1", title="R1", kind="doc", url="https://k8s.io/a",
                      skill_ids=["pods"], status="done", stats={"chunks": 3})
        r2 = Resource(roadmap_id=rm.id, key="r2", stage_id="s1", title="R2", kind="repo",
                      url="https://github.com/off-topic/x", status="done")
        s.add_all([r1, r2])
        s.flush()
        d1 = Document(roadmap_id=rm.id, resource_id=r1.id, url="https://k8s.io/a", kind="page", title="A",
                      markdown=BODY, meta={"n": 1})
        d2 = Document(roadmap_id=rm.id, resource_id=r2.id, url="https://github.com/off-topic/x/README.md",
                      kind="repo_file", title="B", markdown=BODY.replace("Probe", "Zzz"), meta={})
        s.add_all([d1, d2])
        s.flush()
        s.expunge_all()
        docs = [d1, d2]
        rid = rm.id
    for d in docs:
        index_document(engine, index, d, ["pods"], dedupe=False)
    return rid, docs


def _dump(engine, index, rid):
    with session_scope(engine) as s:
        rows = {}
        for m in (Roadmap, Resource, Document, Section):
            rows[m.__tablename__] = sorted(
                (json.dumps(seed._dump(m.__table__, dict(r)), sort_keys=True)
                 for r in s.execute(select(m.__table__)).mappings()))
    pts = sorted(((str(p.id), json.dumps(p.payload, sort_keys=True), seed._vector_json(p.vector))
                  for p in seed._points(index, str(rid))), key=lambda t: t[0], reverse=False)
    return rows, json.dumps(pts, sort_keys=True)


def _export(engine, index, **kw):
    buf = io.BytesIO()
    seed.export_seed(engine, index, "kubernetes", buf, embedder="hash", **kw)
    buf.seek(0)
    return buf


def test_export_import_round_trip(engine, clean):
    idx = _index()
    rid, _ = _build(engine, idx)
    with session_scope(engine) as s:
        s.add(TutorSession(roadmap_id=rid, mode="qa"))
        s.add(LearnerFact(roadmap_id=rid, kind="fact", text="secret", embedding=[0.1, 0.2], embedder="hash"))
    before = _dump(engine, idx, rid)
    assert before[0]["sections"] and json.loads(before[1])
    stream = _export(engine, idx)
    first = json.loads(gzip.decompress(stream.getvalue()).splitlines()[0])
    assert first["meta"]["embedder"] == "hash" and first["meta"]["exported_at"]
    stream.seek(0)
    with session_scope(engine) as s:
        s.execute(delete(Roadmap))
    idx2 = _index()
    counts = seed.import_seed(engine, idx2, stream, embedder="hash")
    assert counts["roadmaps"] == 1 and counts["resources"] == 2 and counts["documents"] == 2
    assert _dump(engine, idx2, rid) == before
    with session_scope(engine) as s:
        assert s.scalar(text("SELECT count(*) FROM tutor_sessions")) == 0
        assert s.scalar(text("SELECT count(*) FROM learner_facts")) == 0


def test_export_excludes_url_prefix(engine, clean):
    idx = _index()
    rid, (d1, d2) = _build(engine, idx)
    full = seed.export_seed(engine, idx, "kubernetes", io.BytesIO(), embedder="hash")
    stream = _export(engine, idx, exclude_urls=["https://github.com/off-topic/"])
    items = [json.loads(x) for x in gzip.decompress(stream.getvalue()).splitlines()]
    docs = [i["row"] for i in items if i.get("table") == "documents"]
    assert [d["id"] for d in docs] == [str(d1.id)]
    secs = [i["row"] for i in items if i.get("table") == "sections"]
    assert secs and {x["document_id"] for x in secs} == {str(d1.id)}
    pts = [i["point"] for i in items if i.get("table") == "qdrant"]
    assert pts and {p["payload"]["document_id"] for p in pts} == {str(d1.id)}
    assert len(pts) < full["points"]


def test_import_refuses_non_empty_db_and_wrong_embedder(engine, clean):
    idx = _index()
    _build(engine, idx)
    stream = _export(engine, idx)
    with pytest.raises(seed.SeedRefused, match="already has a roadmap"):
        seed.import_seed(engine, _index(), stream, embedder="hash")
    stream.seek(0)
    with session_scope(engine) as s:
        s.execute(delete(Roadmap))
    with pytest.raises(seed.SeedRefused, match="embedder"):
        seed.import_seed(engine, _index(), stream, embedder="bge")
    with session_scope(engine) as s:
        assert s.scalar(select(Roadmap.id)) is None


def test_start_requires_demo_mode(db_url, clean, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    with pytest.raises(SystemExit) as e:
        main(["demo", "start", "--budget", "1", "--seed-slug", "kubernetes"])
    assert e.value.code == 2
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("NOTES_EXPORT", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://demo.example.com")
    main(["demo", "start", "--budget", "1", "--seed-slug", "kubernetes"])
    out = json.loads(capsys.readouterr().out)
    assert out["ticket"] and out["signin_deadline"]


def test_start_refuses_an_unpriced_haiku_model(db_url, engine, clean, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("NOTES_EXPORT", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://demo.example.com")
    monkeypatch.setattr(config, "HAIKU_MODEL", "my-foundry-deployment")
    with pytest.raises(SystemExit) as e:
        main(["demo", "start", "--budget", "1", "--seed-slug", "kubernetes"])
    assert e.value.code == 2
    out = capsys.readouterr()
    assert out.out == "" and "my-foundry-deployment" in out.err and "PRICE_TABLE_JSON" in out.err
    with session_scope(engine) as s:
        assert s.scalar(text("SELECT count(*) FROM demo_state")) == 0  # no demo was started


def test_status_lists_visitor_roadmaps(db_url, engine, clean, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("NOTES_EXPORT", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://demo.example.com")
    _build(engine, _index())
    with session_scope(engine) as s:
        rm = create_roadmap(s, slug="mine", title="Mine", source_text="x")
        s.add(Resource(roadmap_id=rm.id, key="a", stage_id="s", title="A", kind="doc", url="u"))
    main(["demo", "start", "--budget", "1", "--seed-slug", "kubernetes"])
    capsys.readouterr()
    main(["demo", "status"])
    out = json.loads(capsys.readouterr().out)
    assert out["active"] is True and out["budget_usd"] == 1.0
    assert out["roadmaps"] == [{"slug": "mine", "title": "Mine", "status": "draft", "resources": 1, "chunks": 0}]


def test_import_stores_sql_null_for_missing_json(engine, clean):
    idx = _index()
    _build(engine, idx)
    with session_scope(engine) as s:
        s.execute(text("UPDATE sections SET quiz = NULL"))
        s.execute(text("UPDATE roadmaps SET spec = NULL"))
        nulls = s.scalar(text("SELECT count(*) FROM sections WHERE quiz IS NULL"))
        total = s.scalar(text("SELECT count(*) FROM sections"))
    stream = _export(engine, idx)
    with session_scope(engine) as s:
        s.execute(delete(Roadmap))
    seed.import_seed(engine, _index(), stream, embedder="hash")
    with session_scope(engine) as s:
        assert s.scalar(text("SELECT count(*) FROM sections WHERE quiz IS NULL")) == nulls == total > 0
        assert s.scalar(text("SELECT count(*) FROM roadmaps WHERE spec IS NULL")) == 1


def test_export_is_read_only_and_creates_nothing(engine, clean):
    idx = _index()
    _build(engine, idx)
    fresh = PlatformIndex(QdrantClient(":memory:"), "absent", HashEmbedder())
    stream = _export(engine, fresh)
    items = [json.loads(x) for x in gzip.decompress(stream.getvalue()).splitlines()]
    assert not [i for i in items if i.get("table") == "qdrant"]
    assert not fresh.client.collection_exists("absent")
    # the export's transaction rejects writes
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.orm import Session
    with Session(engine) as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        with pytest.raises(DBAPIError):
            s.execute(text("DELETE FROM roadmaps"))


def test_export_seed_command_never_migrates(db_url, engine, clean, monkeypatch):
    import backend.tutor.db as db
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("EMBEDDER", "hash")
    monkeypatch.setenv("PLATFORM_QDRANT_URL", ":memory:")
    calls = []
    monkeypatch.setattr(db, "migrate", lambda *a, **k: calls.append(a))
    _build(engine, _index())

    class Out:
        buffer = io.BytesIO()
    monkeypatch.setattr("sys.stdout", Out)
    main(["demo", "export-seed", "--slug", "kubernetes"])
    assert calls == []
    assert gzip.decompress(Out.buffer.getvalue())

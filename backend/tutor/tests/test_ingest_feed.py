"""The ingestion feed: append-only lines per roadmap, written in their own transaction, read back by id."""
import logging
import uuid

import pytest
from sqlalchemy import select

from backend.tutor.db import session_scope
from backend.tutor.ingest import feed
from backend.tutor.models import IngestEvent, Roadmap
from backend.tutor.repo import create_roadmap


@pytest.fixture
def rid(engine):
    slug = f"feed-{uuid.uuid4().hex[:8]}"
    with session_scope(engine) as s:
        rid = create_roadmap(s, slug=slug, title="Feed", source_text="# Feed\n").id
    yield rid
    with session_scope(engine) as s:
        row = s.get(Roadmap, rid)
        if row is not None:
            s.delete(row)


def test_emit_then_read_in_order(engine, rid):
    for i in range(3):
        feed.emit(engine, rid, "page", f"line {i}")
    with session_scope(engine) as s:
        rows = feed.events_after(s, rid)
    assert [r["text"] for r in rows] == ["line 0", "line 1", "line 2"]
    assert [r["id"] for r in rows] == sorted(r["id"] for r in rows)
    assert rows[0]["actor"] == "page" and rows[0]["level"] == "info"
    assert "T" in rows[0]["at"]


def test_events_after_filters_and_limits(engine, rid):
    for i in range(5):
        feed.emit(engine, rid, "agent", f"line {i}")
    with session_scope(engine) as s:
        ids = [r["id"] for r in feed.events_after(s, rid)]
        assert [r["text"] for r in feed.events_after(s, rid, after_id=ids[1])] == ["line 2", "line 3", "line 4"]
        assert len(feed.events_after(s, rid, limit=2)) == 2


def test_emit_clips_text(engine, rid):
    feed.emit(engine, rid, "pdf", "x" * 5000)
    with session_scope(engine) as s:
        (row,) = feed.events_after(s, rid)
    assert len(row["text"]) == 300 and row["text"].endswith("…")


def test_emit_never_raises(engine, caplog):
    with caplog.at_level(logging.ERROR):
        assert feed.emit(engine, uuid.uuid4(), "page", "orphan") is None
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_events_go_with_their_roadmap(engine, rid):
    feed.emit(engine, rid, "stage", "hello")
    with session_scope(engine) as s:
        s.delete(s.get(Roadmap, rid))
    with session_scope(engine) as s:
        assert s.scalars(select(IngestEvent).where(IngestEvent.roadmap_id == rid)).first() is None


def test_unknown_level_or_actor_is_rejected_before_writing(engine, rid, caplog):
    with caplog.at_level(logging.WARNING):
        feed.emit(engine, rid, "page", "x", level="loud")
        feed.emit(engine, rid, "nobody", "x")
    assert caplog.records
    with session_scope(engine) as s:
        assert not feed.events_after(s, rid)


# ---- one line per settled job ----

from backend.tutor.jobs import queue  # noqa: E402
from backend.tutor.jobs.queue import PermanentError, RetryableError  # noqa: E402
from backend.tutor.jobs.worker import JobContext, run_until_idle  # noqa: E402
from backend.tutor.models import Job, Resource  # noqa: E402

URL = "https://kubernetes.io/docs/concepts/workloads/pods/"


def _job(type_, rid, payload=None):
    return Job(id=1, roadmap_id=rid, type=type_, key="k", payload=payload or {})


DESCRIBE_CASES = [
    ("fetch_page", "done", {"words": 3412}, None, "page", "3,412 words extracted", "ok"),
    ("fetch_page", "done", {"duplicate": True}, None, "page", "already fetched", "info"),
    ("fetch_page", "done", {"outcome": "paywall"}, None, "page", "paywall → skipped", "warn"),
    ("expand_playlist", "done", {"videos": 12}, None, "playlist", "12 videos found", "ok"),
    ("video", "done", {"transcript_route": "captions", "segment_route": "chapters"}, None, "video",
     "transcript via captions", "ok"),
    ("video", "done", {"outcome": "video_unavailable"}, None, "video", "unavailable → skipped", "warn"),
    ("pdf", "done", {"pages": 9}, None, "pdf", "9 pages", "ok"),
    ("github_repo", "done", {"files": 5}, None, "repo", "5 files", "ok"),
    ("chunk_embed", "done", {"chunks": 18}, None, "index", "18 chunks embedded", "ok"),
    ("ingest_resource", "done", {"enqueued": "fetch_page"}, None, "resource", "routed to", "info"),
    ("ingest_resource", "done", {"outcome": "no_url"}, None, "resource", "No URL chosen", "warn"),
    ("fetch_page", "done", {"weird": 1}, None, "page", "done", "info"),
    ("fetch_page", "retry", None, "RetryableError: timeout", "page", "will retry", "warn"),
    ("pdf", "retry", None, "RetryableError: timeout", "pdf", "will retry", "warn"),
    ("fetch_page", "dead", None, "PermanentError: 404", "page", "failed: PermanentError: 404", "error"),
    ("github_repo", "dead", None, "PermanentError: 404", "repo", "failed: PermanentError: 404", "error"),
]


@pytest.mark.parametrize("type_,status,result,error,actor,contains,level", DESCRIBE_CASES)
def test_describe_lines(engine, rid, type_, status, result, error, actor, contains, level):
    with session_scope(engine) as s:
        got = feed.describe(s, _job(type_, rid, {"url": URL}), status, result, error)
    assert got is not None
    assert got[0] == actor and contains in got[1] and got[2] == level
    assert got[1].startswith(URL)


@pytest.mark.parametrize("type_", ["agent_plan", "agent_recover", "summarize_document", "recheck",
                                   "curate_session"])
def test_describe_skips_tutor_and_orchestration_jobs(engine, rid, type_):
    with session_scope(engine) as s:
        assert feed.describe(s, _job(type_, rid), "done", {"x": 1}, None) is None


def test_describe_names_the_resource(engine, rid):
    with session_scope(engine) as s:
        res = Resource(roadmap_id=rid, key="r1", stage_id="s1", title="Pods", kind="doc", url=URL)
        s.add(res)
        s.flush()
        rid_res = res.id
        untitled = Resource(roadmap_id=rid, key="r2", stage_id="s1", title="A book", kind="other", url=None)
        s.add(untitled)
        s.flush()
        by_title = feed.describe(
            s, _job("pdf", rid, {"resource_id": str(untitled.id)}), "done", {"pages": 2}, None)
        by_url = feed.describe(
            s, _job("fetch_page", rid, {"resource_id": str(rid_res)}), "done", {"words": 10}, None)
        child = feed.describe(
            s, _job("fetch_page", rid, {"resource_id": str(rid_res), "url": URL + "child/", "depth": 1}),
            "done", {"words": 10}, None)
        bare = feed.describe(s, _job("fetch_page", rid, {}), "done", {"words": 10}, None)
    assert by_url[1].startswith(URL)
    assert child[1].startswith(URL + "child/")  # the child page, not the root resource
    assert by_title[1].startswith("A book")
    assert bare[1].startswith("page")


def _spy_ctx(engine):
    return JobContext(engine=engine)


def test_retry_then_dead_lines(engine, rid, monkeypatch):
    from datetime import datetime, timedelta, timezone

    state = {"now": datetime(2030, 1, 1, tzinfo=timezone.utc)}
    monkeypatch.setattr(queue, "clock", lambda: state["now"])
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        queue.enqueue(s, type="fetch_page", roadmap_id=rid, payload={"url": URL}, key=f"fp:{rid}", max_attempts=3)
        s.commit()
    attempts = {"n": 0}

    def handler(c, j):
        attempts["n"] += 1
        raise RetryableError("timeout") if attempts["n"] < 3 else PermanentError("404")

    for _ in range(3):
        run_until_idle(_spy_ctx(engine), {"fetch_page": handler}, roadmap_id=rid, on_job=feed.job_hook)
        state["now"] += timedelta(seconds=1000)
    with session_scope(engine) as s:
        rows = feed.events_after(s, rid)
    assert [r["level"] for r in rows] == ["warn", "warn", "error"]
    assert all(r["actor"] == "page" for r in rows)


def test_job_completes_when_feed_write_fails(engine, rid, monkeypatch):
    from sqlalchemy.orm import Session

    def boom(*a, **k):
        raise RuntimeError("feed down")

    monkeypatch.setattr(feed, "emit", boom)
    with Session(engine) as s:
        j = queue.enqueue(s, type="fetch_page", roadmap_id=rid, payload={"url": URL}, key=f"fp2:{rid}")
        s.commit()
        jid = j.id
    run_until_idle(_spy_ctx(engine), {"fetch_page": lambda c, j: {"words": 5}}, roadmap_id=rid,
                   on_job=feed.job_hook)
    with Session(engine) as s:
        assert s.get(Job, jid).status == "done"


def test_stage_lines_in_order(engine, tmp_path):
    from datetime import datetime, timezone

    from backend.tutor.ingest import handlers as H
    from backend.tutor.tests.test_ingestion_flow import _ctx as flow_ctx
    from backend.tutor.tests.test_ingestion_flow import _e2e_site, _roadmap as flow_roadmap

    now = [datetime.now(timezone.utc)]
    from datetime import timedelta

    from sqlalchemy.orm import Session

    ctx = flow_ctx(engine, _e2e_site(tmp_path))
    real_clock = queue.clock
    queue.clock = lambda: now[0]
    try:
        rid = flow_roadmap(engine, "stagefeed", [("docs", "doc", "https://flow.test/docs/"),
                                                 ("gone", "article", "https://flow.test/gone")])
        hook = H.settled_hook(ctx.engine, ctx.settings)
        for _ in range(40):
            run_until_idle(ctx, H.HANDLERS, roadmap_id=rid, on_settled=hook, on_job=feed.job_hook)
            with Session(engine) as s:
                if queue.is_roadmap_settled(s, rid):
                    break
            now[0] += timedelta(seconds=queue.BACKOFF_CAP_S * 2)
        with session_scope(engine) as s:
            rows = [r for r in feed.events_after(s, rid) if r["actor"] == "stage"]
        try:
            texts = [r["text"] for r in rows]
            assert texts[0] == "Plan: 2 resources queued"
            assert texts[1].startswith("All jobs finished")
            assert texts[2].startswith("Ready with gaps")
            assert len(texts) == 3 and rows[2]["level"] == "warn"
        finally:
            with session_scope(engine) as s:
                s.delete(s.get(Roadmap, rid))
    finally:
        queue.clock = real_clock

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


def test_emit_for_a_deleted_roadmap_logs_one_debug_line(engine, caplog):
    """A roadmap deleted mid-ingest: the insert breaks its foreign key. That is expected, not an error."""
    with caplog.at_level(logging.DEBUG, logger=feed.log.name):
        assert feed.emit(engine, uuid.uuid4(), "page", "orphan") is None
    mine = [r for r in caplog.records if r.name == feed.log.name]
    assert len(mine) == 1 and mine[0].levelno == logging.DEBUG and mine[0].exc_info is None


def test_emit_never_raises(engine, rid, caplog, monkeypatch):
    class Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("database down")

    monkeypatch.setattr(feed, "Session", Broken)
    with caplog.at_level(logging.ERROR):
        assert feed.emit(engine, rid, "page", "line") is None
    assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)


def test_emit_takes_the_roadmap_lock_before_inserting(engine, rid):
    """Per-roadmap inserts commit in id order (an advisory lock held to commit), so a reader resuming from the
    last id it saw never skips a lower id that committed late."""
    from sqlalchemy import event

    seen = []

    def spy(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        feed.emit(engine, rid, "page", "line")
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    lock = next(i for i, st in enumerate(seen) if "pg_advisory_xact_lock" in st)
    insert = next(i for i, st in enumerate(seen) if st.lstrip().upper().startswith("INSERT INTO INGEST_EVENTS"))
    assert lock < insert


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
from backend.tutor.models import Document, Job, Resource  # noqa: E402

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
    ("video", "done", {"transcript_route": None, "segment_route": "whole", "reason": "no_captions"}, None, "video",
     ": no transcript (the video has no captions) → title only", "warn"),
    ("video", "done", {"transcript_route": None, "segment_route": "whole", "reason": "captions_blocked"}, None,
     "video", ": no transcript (YouTube blocked the captions request) → title only", "warn"),
    ("expand_playlist", "done", {"videos": 0}, None, "playlist", ": the playlist is empty", "warn"),
    ("fetch_page", "retry", None, "RetryableError: timeout", "page", ": timeout, will retry", "warn"),
    ("pdf", "retry", None, "RetryableError: timeout", "pdf", ": timeout, will retry", "warn"),
    ("fetch_page", "dead", None, "PermanentError: 404", "page", ": failed: 404", "error"),
    ("github_repo", "dead", None, "PermanentError: 404", "repo", ": failed: 404", "error"),
    ("fetch_page", "dead", None, "PermanentError: ", "page", ": failed", "error"),
    ("fetch_page", "dead", None, "KeyError: 'video_id'", "page", ": failed (internal error: KeyError)", "error"),
    ("fetch_page", "retry", None, "KeyError: 'video_id'", "page", ": temporary error, will retry", "warn"),
    ("fetch_page", "dead", None, None, "page", ": failed (internal error)", "error"),
]


@pytest.mark.parametrize("type_,status,result,error,actor,contains,level", DESCRIBE_CASES)
def test_describe_lines(engine, rid, type_, status, result, error, actor, contains, level):
    with session_scope(engine) as s:
        got = feed.describe(s, _job(type_, rid, {"url": URL}), status, result, error)
    assert got is not None
    assert got[0] == actor and contains in got[1] and got[2] == level
    assert got[1].startswith(URL)
    if contains.startswith(": "):  # the whole line
        assert got[1] == URL + contains


SQL_ERROR = ('IntegrityError: (psycopg.errors.UniqueViolation) duplicate key value violates unique constraint '
             '"uq_sections"\nDETAIL:  Key (id)=(secret-section) already exists.\n'
             '[SQL: INSERT INTO sections (id, text) VALUES (%(id)s, %(text)s)]\n'
             "[parameters: {'id': 'secret-section', 'text': 'PAGE CONTENT from db.internal:5432'}]")


@pytest.mark.parametrize("status,want,level", [
    ("dead", ": failed (internal error: IntegrityError)", "error"),
    ("retry", ": temporary error, will retry", "warn"),
])
def test_internal_error_text_never_reaches_the_feed(engine, rid, status, want, level):
    with session_scope(engine) as s:
        actor, text, got_level = feed.describe(s, _job("fetch_page", rid, {"url": URL}), status, None, SQL_ERROR)
    assert text == URL + want and got_level == level
    for leak in ("[SQL", "parameters", "secret-section", "PAGE CONTENT", "db.internal", "duplicate key"):
        assert leak not in text


def test_internal_error_from_a_handler_is_hidden(engine, rid):
    """The worker formats the error as `TypeName: message` before the hook sees it; a SQLAlchemy error's
    message carries the statement and its parameters, and none of it may reach a line."""
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        queue.enqueue(s, type="fetch_page", roadmap_id=rid, payload={"url": URL}, key=f"fp-int:{rid}",
                      max_attempts=1)
        s.commit()

    def handler(c, j):
        raise IntegrityError("INSERT INTO sections (text) VALUES (%(text)s)", {"text": "PAGE CONTENT"},
                             Exception("duplicate key"))

    run_until_idle(_spy_ctx(engine), {"fetch_page": handler}, roadmap_id=rid, on_job=feed.job_hook)
    with session_scope(engine) as s:
        (row,) = feed.events_after(s, rid)
    assert row["text"] == f"{URL}: failed (internal error: IntegrityError)" and row["level"] == "error"


def test_engine_hides_statement_parameters(engine):
    from backend.tutor.db import make_engine

    eng = make_engine(engine.url.render_as_string(hide_password=False))
    try:
        assert eng.hide_parameters is True
    finally:
        eng.dispose()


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
        # a playlist's videos each name their own video, not the playlist resource
        video = feed.describe(s, _job("video", rid, {"resource_id": str(rid_res), "video_id": "dQw4w9WgXcQ",
                                                     "playlist_id": "PL1"}), "done", {"transcript_route": "captions"},
                              None)
        doc = Document(roadmap_id=rid, resource_id=rid_res, url=URL + "doc/", kind="page", title="Doc")
        untitled_doc = Document(roadmap_id=rid, resource_id=rid_res, url="", kind="page", title="Only a title")
        s.add_all([doc, untitled_doc])
        s.flush()
        index = feed.describe(s, _job("chunk_embed", rid, {"resource_id": str(rid_res), "document_id": str(doc.id)}),
                              "done", {"chunks": 3}, None)
        index_title = feed.describe(
            s, _job("chunk_embed", rid, {"resource_id": str(rid_res), "document_id": str(untitled_doc.id)}),
            "done", {"chunks": 3}, None)
        # one failing lookup does not skip the next
        bad_doc = feed.describe(s, _job("chunk_embed", rid, {"resource_id": str(rid_res), "document_id": "nope"}),
                                "done", {"chunks": 3}, None)
        bare_index = feed.describe(s, _job("chunk_embed", rid, {}), "done", {"chunks": 3}, None)
    assert by_url[1].startswith(URL)
    assert child[1].startswith(URL + "child/")  # the child page, not the root resource
    assert by_title[1].startswith("A book")
    assert bare[1].startswith("page")
    assert video[1].startswith("https://www.youtube.com/watch?v=dQw4w9WgXcQ: ")
    assert index[1].startswith(URL + "doc/: ")
    assert index_title[1].startswith("Only a title: ")
    assert bad_doc[1].startswith(URL + ": ")
    assert bare_index[1].startswith("index: ")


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
    assert [r["text"] for r in rows] == [f"{URL}: timeout, will retry"] * 2 + [f"{URL}: failed: 404"]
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


# ---- stage lines: resume, settle, announce ----

def _stage_lines(engine, rid):
    with session_scope(engine) as s:
        return [r for r in feed.events_after(s, rid) if r["actor"] == "stage"]


def test_approving_a_proposal_writes_a_resumed_line_and_restarts_the_run(engine, rid):
    from backend.tutor.ingest import service

    with session_scope(engine) as s:
        assert service.progress(s, s.get(Roadmap, rid))["run_started_at"] is None
    feed.emit(engine, rid, "stage", "Plan: 2 resources queued")
    feed.emit(engine, rid, "stage", "Ready: 2 resources, 9 chunks", "ok")
    with session_scope(engine) as s:
        s.get(Roadmap, rid).status = "ready"
        prop = Resource(roadmap_id=rid, key="p", stage_id="s1", title="P", kind="article",
                        url="https://alt.test/p", status="proposed", proposed_by="agent", proposal_reason="r")
        s.add(prop)
        s.flush()
        prop_id = prop.id
    with session_scope(engine) as s:
        assert service.progress(s, s.get(Roadmap, rid))["run_started_at"] == _stage_lines(engine, rid)[0]["at"]
        service.approve_proposal(s, prop_id)
        assert [r["text"] for r in _stage_lines(engine, rid)][-1] != "Resumed: 1 resource added"  # not before commit
    lines = _stage_lines(engine, rid)
    assert lines[-1]["text"] == "Resumed: 1 resource added" and lines[-1]["level"] == "info"
    with session_scope(engine) as s:
        assert service.progress(s, s.get(Roadmap, rid))["run_started_at"] == lines[-1]["at"]


def test_a_rolled_back_proposal_approval_writes_no_line(engine, rid):
    from backend.tutor.ingest import service

    with session_scope(engine) as s:
        prop = Resource(roadmap_id=rid, key="p", stage_id="s1", title="P", kind="article",
                        url="https://alt.test/p", status="proposed", proposed_by="agent", proposal_reason="r")
        s.add(prop)
        s.flush()
        prop_id = prop.id
    with pytest.raises(RuntimeError):
        with session_scope(engine) as s:
            service.approve_proposal(s, prop_id)
            raise RuntimeError("request failed later")
    assert _stage_lines(engine, rid) == []


@pytest.mark.parametrize("settings,want", [
    (None, "All jobs finished"),
    ("off", "All jobs finished"),
    ("on", "All jobs finished, checking for gaps"),
])
def test_settle_line_mentions_the_gap_check_only_with_the_agent(engine, rid, monkeypatch, settings, want):
    from types import SimpleNamespace

    from backend.tutor.ingest import handlers as H

    monkeypatch.setattr(H, "finalize_roadmap", lambda *a, **k: None)
    monkeypatch.setattr(H, "_start_recovery", lambda *a, **k: True)
    s = None if settings is None else SimpleNamespace(ingest_agent=settings == "on")
    H.settled_hook(engine, s)(rid)
    assert [r["text"] for r in _stage_lines(engine, rid)] == [want]


def _settled(engine, rid, status, resources):
    with session_scope(engine) as s:
        s.get(Roadmap, rid).status = status
        for i, (st, chunks) in enumerate(resources):
            s.add(Resource(roadmap_id=rid, key=f"r{i}", stage_id="s1", title=f"R{i}", kind="doc",
                           url=f"https://ok.test/{i}", status=st, stats={"chunks": chunks}))


@pytest.mark.parametrize("status,resources,text,level", [
    ("ready", [("done", 1)], "Ready: 1 resource, 1 chunk", "ok"),
    ("ready", [("done", 1200), ("done", 34)], "Ready: 2 resources, 1,234 chunks", "ok"),
    ("ready_with_gaps", [("done", 4), ("partial", 2), ("failed", 0), ("skipped", 0)],
     "Ready with gaps: 1 done, 1 partial, 2 not ingested, 6 chunks", "warn"),
    ("ready_with_gaps", [], "Ready with gaps: nothing to index, 0 chunks", "warn"),
    ("failed", [("failed", 0)], "Failed: no resource could be ingested", "error"),
])
def test_announce_lines(engine, rid, status, resources, text, level):
    from backend.tutor.ingest.report import _announce

    _settled(engine, rid, status, resources)
    _announce(engine, rid)
    (line,) = _stage_lines(engine, rid)
    assert (line["text"], line["level"]) == (text, level)

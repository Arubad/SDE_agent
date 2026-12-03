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

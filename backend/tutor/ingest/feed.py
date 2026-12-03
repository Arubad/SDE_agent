"""The live ingestion feed: short plain-words lines (URLs, titles, counts, outcomes, reasons; never page content,
transcripts or prompts), appended per roadmap and read back by id."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ..models import IngestEvent

log = logging.getLogger(__name__)

ACTORS = ("agent", "page", "playlist", "video", "pdf", "repo", "index", "resource", "stage")
LEVELS = ("info", "ok", "warn", "error")
MAX_TEXT = 300


def emit(engine: Engine, roadmap_id: uuid.UUID, actor: str, text: str, level: str = "info") -> None:
    """Append one line in its own transaction, so a failed write never touches the caller's. Never raises."""
    try:
        if actor not in ACTORS or level not in LEVELS:
            log.warning("feed line dropped: unknown actor %r or level %r", actor, level)
            return
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 1] + "…"
        with Session(engine) as s, s.begin():
            s.add(IngestEvent(roadmap_id=roadmap_id, actor=actor, text=text, level=level))
    except Exception:
        log.exception("feed line could not be written (roadmap %s)", roadmap_id)


def events_after(session: Session, roadmap_id: uuid.UUID, after_id: int = 0, limit: int = 500) -> list[dict]:
    rows = session.scalars(
        select(IngestEvent)
        .where(IngestEvent.roadmap_id == roadmap_id, IngestEvent.id > after_id)
        .order_by(IngestEvent.id)
        .limit(limit)
    )
    return [{"id": r.id, "at": r.at.isoformat(), "actor": r.actor, "text": r.text, "level": r.level} for r in rows]

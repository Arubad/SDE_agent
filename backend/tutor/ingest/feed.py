"""The live ingestion feed: short plain-words lines (URLs, titles, counts, outcomes, reasons; never page content,
transcripts or prompts), appended per roadmap and read back by id."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ..models import Document, IngestEvent, Job, Resource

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


# What each job type is called when the line has no URL or title to name, and which actor writes its lines.
LABELS = {"fetch_page": "page", "expand_playlist": "playlist", "video": "video", "pdf": "PDF",
          "github_repo": "repo", "chunk_embed": "index", "ingest_resource": "resource"}
JOB_ACTORS = {"fetch_page": "page", "expand_playlist": "playlist", "video": "video", "pdf": "pdf",
              "github_repo": "repo", "chunk_embed": "index", "ingest_resource": "resource"}

# Mirrors REASONS in web/src/format.ts (the wording of the ingestion report).
REASONS = {
    "not_found": "Page not found (HTTP 404)",
    "gone": "Page removed (HTTP 410)",
    "robots_denied": "The site's robots.txt does not allow crawling it",
    "login_wall": "Behind a login",
    "paywall": "Behind a paywall",
    "bot_protection": "Blocked by the site's bot protection",
    "needs_browser": "Needs a browser to render, and the browser could not render it",
    "too_large": "Too large to ingest",
    "unsupported_type": "Unsupported file type",
    "private_address": "Points at a private network address",
    "dns_failure": "The site's address could not be found",
    "no_url": "No URL chosen",
    "no_text": "No readable text on the page",
    "no_content": "Nothing could be ingested",
    "error": "Could not be fetched",
    "index_error": "Could not be indexed",
    "captions_blocked": "YouTube blocked the captions request",
    "no_captions": "The video has no captions",
    "video_unavailable": "The video is unavailable",
    "empty_playlist": "The playlist is empty",
    "pdf_unreadable": "The PDF could not be read",
}


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _subject(session: Session, job: Job) -> str:
    """The payload's own URL (a child page carries its page URL), else the resource's URL, else its title; else
    the job type's label."""
    p = job.payload or {}
    if p.get("url"):
        return p["url"]
    try:
        for key, model in (("resource_id", Resource), ("document_id", Document)):
            if p.get(key):
                row = session.get(model, uuid.UUID(str(p[key])))
                if row is not None and (row.url or row.title):
                    return row.url or row.title
    except Exception:
        log.exception("feed subject lookup failed for job %s", job.id)
    return LABELS.get(job.type, job.type)


def _skipped(subject: str, code: str) -> str:
    short = code.removeprefix("video_").removeprefix("pdf_").replace("_", " ")
    reason = REASONS.get(code, code)
    return f"{subject}: {short} → skipped ({reason})"


def _done(job_type: str, subject: str, result: dict | None) -> tuple[str, str]:
    """(text, level) for a finished job."""
    r = result or {}
    if r.get("duplicate"):
        return f"{subject}: already fetched", "info"
    if r.get("outcome"):
        return _skipped(subject, str(r["outcome"])), "warn"
    if job_type == "ingest_resource" and r.get("enqueued"):
        return f"{subject}: routed to {LABELS.get(r['enqueued'], r['enqueued'])}", "info"
    if job_type == "fetch_page" and "words" in r:
        return f"{subject}: {_plural(int(r['words']), 'word')} extracted", "ok"
    if job_type == "expand_playlist" and "videos" in r:
        return f"{subject}: {_plural(int(r['videos']), 'video')} found", "ok"
    if job_type == "video" and r.get("transcript_route"):
        seg = f", segments from {r['segment_route']}" if r.get("segment_route") else ""
        return f"{subject}: transcript via {r['transcript_route']}{seg}", "ok"
    if job_type == "pdf" and "pages" in r:
        return f"{subject}: {_plural(int(r['pages']), 'page')}", "ok"
    if job_type == "github_repo" and "files" in r:
        return f"{subject}: {_plural(int(r['files']), 'file')}", "ok"
    if job_type == "chunk_embed" and "chunks" in r:
        return f"{subject}: {_plural(int(r['chunks']), 'chunk')} embedded", "ok"
    return f"{subject}: done", "info"


def describe(session: Session, job: Job, status: str, result: dict | None, error: str | None
             ) -> tuple[str, str, str] | None:
    """The feed line (actor, text, level) for a settled job attempt, or None when the job makes no line (the
    agent writes its own; summaries and rechecks are not orchestration the visitor needs; tutor jobs)."""
    actor = JOB_ACTORS.get(job.type)
    if actor is None:
        return None
    subject = _subject(session, job)
    if status == "done":
        text, level = _done(job.type, subject, result)
        return actor, text, level
    from backend.core.redact import redact

    err = redact(error or "error")
    if status == "retry":
        return actor, f"{subject}: {err}, will retry", "warn"
    return actor, f"{subject}: failed: {err}", "error"


def job_hook(engine: Engine, job: Job, status: str, result: dict | None, error: str | None) -> None:
    """The worker's `on_job` hook: one line per settled attempt. Never raises."""
    try:
        with Session(engine) as s:
            line = describe(s, job, status, result, error)
        if line is not None:
            emit(engine, job.roadmap_id, *line)
    except Exception:
        log.exception("feed line for job %s could not be built", job.id)

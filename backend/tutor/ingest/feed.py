"""The live ingestion feed: short plain-words lines (URLs, titles, counts, outcomes, reasons; never page content,
transcripts or prompts), appended per roadmap and read back by id."""
from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import or_, select, text as sql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Document, IngestEvent, Job, Resource

log = logging.getLogger(__name__)

ACTORS = ("agent", "page", "playlist", "video", "pdf", "repo", "index", "resource", "stage")
LEVELS = ("info", "ok", "warn", "error")
MAX_TEXT = 300
FK_VIOLATION = "23503"


def emit(engine: Engine, roadmap_id: uuid.UUID, actor: str, text: str, level: str = "info") -> None:
    """Append one line in its own transaction, so a failed write never touches the caller's. Never raises."""
    try:
        if actor not in ACTORS or level not in LEVELS:
            log.warning("feed line dropped: unknown actor %r or level %r", actor, level)
            return
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 1] + "…"
        with Session(engine) as s, s.begin():
            # Held until commit, so one roadmap's lines commit in id order: a reader resuming after the last id
            # it saw can never skip a lower id that committed late.
            s.execute(sql("SELECT pg_advisory_xact_lock(hashtextextended(:rid, 0))"), {"rid": str(roadmap_id)})
            s.add(IngestEvent(roadmap_id=roadmap_id, actor=actor, text=text, level=level))
    except IntegrityError as e:
        if getattr(e.orig, "sqlstate", None) != FK_VIOLATION:
            log.exception("feed line could not be written (roadmap %s)", roadmap_id)
        else:  # the roadmap was deleted mid-ingest; its lines would go with it anyway
            log.debug("feed line dropped: roadmap %s no longer exists", roadmap_id)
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


# The stage lines that start a run: approving the roadmap, or approving a proposal on a settled one.
RUN_STARTS = ("Plan:", "Resumed:")


def run_started_at(session: Session, roadmap_id: uuid.UUID) -> str | None:
    """When the current ingestion run started (the latest run-start stage line), or None before the first."""
    at = session.scalar(
        select(IngestEvent.at)
        .where(IngestEvent.roadmap_id == roadmap_id, IngestEvent.actor == "stage",
               or_(*(IngestEvent.text.startswith(p, autoescape=True) for p in RUN_STARTS)))
        .order_by(IngestEvent.id.desc())
        .limit(1)
    )
    return at.isoformat() if at is not None else None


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


def _named(session: Session, job: Job, model, key: str) -> str | None:
    """The URL, else the title, of the row the payload's `key` points at; None when there is none. Never raises."""
    value = (job.payload or {}).get(key)
    if not value:
        return None
    try:
        row = session.get(model, uuid.UUID(str(value)))
        return (row.url or row.title or None) if row is not None else None
    except Exception:
        log.exception("feed subject lookup (%s) failed for job %s", key, job.id)
        return None


def _subject(session: Session, job: Job) -> str:
    """What the line is about, most specific first: the payload's own URL (a child page carries its page URL),
    the document being indexed, the video (one playlist resource has many), the resource; else the job type's
    label."""
    p = job.payload or {}
    if p.get("url"):
        return p["url"]
    named = _named(session, job, Document, "document_id")
    if named:
        return named
    if p.get("video_id"):
        return f"https://www.youtube.com/watch?v={p['video_id']}"
    return _named(session, job, Resource, "resource_id") or LABELS.get(job.type, job.type)


def _lower_first(text: str) -> str:
    """'The video has no captions' -> 'the video has no captions'; 'YouTube ...' keeps its capital."""
    first = text.split(" ", 1)[0]
    if first[:1].isupper() and first[1:].islower():  # a plain capitalised word, not a name like YouTube or PDF
        return text[0].lower() + text[1:]
    return text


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
        if not int(r["videos"]):
            return f"{subject}: {_lower_first(REASONS['empty_playlist'])}", "warn"
        return f"{subject}: {_plural(int(r['videos']), 'video')} found", "ok"
    if job_type == "video" and r.get("transcript_route"):
        seg = f", segments from {r['segment_route']}" if r.get("segment_route") else ""
        return f"{subject}: transcript via {r['transcript_route']}{seg}", "ok"
    if job_type == "video" and "transcript_route" in r:  # indexed from its title and description only
        why = f" ({_lower_first(REASONS.get(r['reason'], r['reason']))})" if r.get("reason") else ""
        return f"{subject}: no transcript{why} → title only", "warn"
    if job_type == "pdf" and "pages" in r:
        return f"{subject}: {_plural(int(r['pages']), 'page')}", "ok"
    if job_type == "github_repo" and "files" in r:
        return f"{subject}: {_plural(int(r['files']), 'file')}", "ok"
    if job_type == "chunk_embed" and "chunks" in r:
        return f"{subject}: {_plural(int(r['chunks']), 'chunk')} embedded", "ok"
    return f"{subject}: done", "info"


# The errors handlers raise with their own words; only these messages reach a line.
OWN_ERRORS = ("PermanentError", "RetryableError")
_ERROR = re.compile(r"([A-Za-z_]\w*):(?: (.*))?", re.DOTALL)


def _error_parts(error: str | None) -> tuple[str | None, str]:
    """('PermanentError', '404') from the worker's 'PermanentError: 404'; (None, '') when it has no type name."""
    m = _ERROR.fullmatch(error or "")
    return (m.group(1), (m.group(2) or "").strip()) if m else (None, "")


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
    kind, message = _error_parts(error)
    if kind not in OWN_ERRORS:  # any other error's text may carry SQL, parameters, hosts or paths: name its type
        if status == "retry":
            return actor, f"{subject}: temporary error, will retry", "warn"
        return actor, f"{subject}: failed (internal error{f': {kind}' if kind else ''})", "error"
    from backend.core.redact import redact

    msg = redact(message)
    if status == "retry":
        return actor, f"{subject}: {msg or 'temporary error'}, will retry", "warn"
    return actor, f"{subject}: failed" + (f": {msg}" if msg else ""), "error"


def job_hook(engine: Engine, job: Job, status: str, result: dict | None, error: str | None) -> None:
    """The worker's `on_job` hook: one line per settled attempt. Never raises."""
    try:
        with Session(engine) as s:
            line = describe(s, job, status, result, error)
        if line is not None:
            emit(engine, job.roadmap_id, *line)
    except Exception:
        log.exception("feed line for job %s could not be built", job.id)

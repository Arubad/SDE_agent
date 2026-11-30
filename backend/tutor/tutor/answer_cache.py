"""The answer cache (D12, plan decision B2): a qa-mode answer kept for a repeat of the same question.

- What is looked up (`cacheable_turn`): a qa-mode session's first turn (empty history), free text, no URL in it.
- What is stored (`storable`): an answer whose tool loop ended normally (`stop == "answered"`), that cites the
  roadmap, has no web sources and raised no notice (a step limit, a cut-off, a contradiction).
- Matching: `lookup` and `store` embed `normalize(question)` (after `redact`). A hit needs cosine similarity of at
  least SIMILARITY with a row of the same roadmap, mode and embedder. Under an embedder in EXACT_ONLY (the hash
  embedder: a bag of hashed words with no meaning) a hit also needs the same question digest, so there only an
  exact repeat (case, surrounding spaces and trailing `?!.` aside) hits.
- No question text is stored (D3: learner messages live only under the raw-message consent). A row keeps
  `question_digest`, the sha256 hex of `normalize(redact(question))`, and that form's embedding; the answer is the
  sanitised reply text the learner saw, `sources` its roadmap sources.
- Lifetime: `expire` (the retention step `expire-answer-cache`) removes rows older than `answer_cache_ttl_days`;
  `invalidate` removes a roadmap's rows when its ingestion settles (`ingest/handlers.settled_hook`); `purge_in`
  removes every row when the learner revokes personal-memory (purging facts) or raw-message consent
  (`memory_api.put_settings`), since an answer may restate its question; rows go with their roadmap by cascade.

Every function is sync and opens its own `session_scope`; a caller on an event loop runs it in a thread.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, delete, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.core.redact import redact
from backend.core.trace import current_trace
from backend.tutor.db import session_scope
from backend.tutor.ingest.embed import Embedder
from backend.tutor.learner.store import embedder_name
from backend.tutor.mcp.policy import text_urls
from backend.tutor.models import AnswerCache
from backend.tutor.repo import get_roadmap_by_slug

SIMILARITY = 0.95
EXACT_ONLY = frozenset({"HashEmbedder"})  # embedder classes whose vectors carry no meaning: exact repeats only
CANDIDATES = 5  # nearest rows checked for a hit (more than one only matters under EXACT_ONLY)
_TRAILING = "?!."


def normalize(question: str) -> str:
    """Lower-cased, surrounding whitespace and trailing `?`, `!` and `.` removed."""
    return question.strip().lower().rstrip(_TRAILING).strip()


def _distance(vec: list[float], name: str):
    """Cosine distance, computed only for rows of this embedder (as `learner.store._safe_distance`): SQL gives no
    evaluation order for AND, so the WHERE filter alone cannot keep `<=>` away from vectors of another dimension."""
    return case((AnswerCache.embedder == name, AnswerCache.embedding.cosine_distance(vec)), else_=None)


def digest(question: str) -> str:
    """The sha256 hex of the normalized, redacted question: what a row keeps instead of the question."""
    return hashlib.sha256(normalize(redact(question)).encode("utf-8")).hexdigest()


def _key(embedder: Embedder, question: str) -> tuple[str, list[float] | None]:
    """The question's digest and the embedding of its normalized redacted form; None for a question with no words
    (an all-zero vector has no direction, so its cosine distance is undefined)."""
    key = normalize(redact(question))
    vec = embedder.embed([key])[0] if key else None
    return digest(question), vec if vec is not None and any(vec) else None


def lookup(engine: Engine, embedder: Embedder, *, roadmap: str, mode: str, question: str,
           ttl_days: int | None = None) -> dict | None:
    """The cached answer for `question`, `{"answer", "sources", "similarity"}`, or None. Runs inside a
    `cache_lookup` span (kind `cache`) recording `hit` and, when a row was compared, the best `similarity`.
    With `ttl_days`, rows older than that are ignored (retention removes them later)."""
    with current_trace().span("cache_lookup", kind="cache") as span:
        span.set(hit=False)
        key, vec = _key(embedder, question)
        if vec is None:
            return None
        name = embedder_name(embedder)
        exact = type(embedder).__name__ in EXACT_ONLY
        with session_scope(engine) as s:
            rm = get_roadmap_by_slug(s, roadmap)
            if rm is None:
                return None
            where = [AnswerCache.roadmap_id == rm.id, AnswerCache.mode == mode, AnswerCache.embedder == name]
            if ttl_days is not None:
                where.append(AnswerCache.created_at >= datetime.now(timezone.utc) - timedelta(days=ttl_days))
            dist = _distance(vec, name)
            rows = s.execute(select(AnswerCache, dist.label("d")).where(*where).order_by(dist)
                             .limit(CANDIDATES)).all()
            if rows:
                span.set(similarity=round(1 - rows[0].d, 4))
            for row, d in rows:
                similarity = 1 - d
                if similarity < SIMILARITY:
                    break
                if exact and row.question_digest != key:
                    continue
                span.set(hit=True, similarity=round(similarity, 4))
                return {"answer": row.answer, "sources": list(row.sources or []), "similarity": similarity}
        return None


def store(engine: Engine, embedder: Embedder, *, roadmap: str, mode: str, question: str, answer: str,
          sources: list) -> None:
    """Keep `answer` for `question` (only its digest and embedding are stored). A question with no words, or an
    unknown roadmap, is not stored."""
    key, vec = _key(embedder, question)
    if vec is None:
        return
    with session_scope(engine) as s:
        rm = get_roadmap_by_slug(s, roadmap)
        if rm is None:
            return
        s.add(AnswerCache(id=uuid.uuid4(), roadmap_id=rm.id, mode=mode, question_digest=key, embedding=vec,
                          embedder=embedder_name(embedder), answer=answer, sources=list(sources)))


def cacheable_turn(state: dict, inp: dict, history: list) -> bool:
    """A qa-mode first turn (empty history) of free text with no URL in it."""
    return (state.get("mode") == "qa" and not history and isinstance(inp.get("text"), str)
            and not text_urls(inp["text"]))


def storable(result: Any, web: list, notice: str | None) -> bool:
    """The loop ended normally, cited the roadmap, used no web source and raised no notice."""
    return result.stop == "answered" and bool(result.sources) and not web and not notice


def invalidate(engine: Engine, roadmap_id) -> int:
    """Delete a roadmap's cached answers (its ingestion settled: the index may have changed). Returns how many."""
    with session_scope(engine) as s:
        return s.execute(delete(AnswerCache).where(AnswerCache.roadmap_id == roadmap_id)).rowcount


def purge_in(s: Session) -> int:
    """Delete every cached answer inside the caller's transaction (a consent revoke). Returns how many."""
    return s.execute(delete(AnswerCache)).rowcount


def expire(engine: Engine, ttl_days: int) -> int:
    """Delete cached answers older than `ttl_days`. Returns how many."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=ttl_days)
    with session_scope(engine) as s:
        return s.execute(delete(AnswerCache).where(AnswerCache.created_at < cutoff)).rowcount

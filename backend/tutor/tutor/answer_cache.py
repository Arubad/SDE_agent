"""The answer cache (D12, plan decision B2): a qa-mode answer kept for an exact repeat of the same question.

- What is looked up (`cacheable_turn`): a qa-mode session's first turn (empty history), free text, no URL in it.
- What is stored (`storable`): an answer whose tool loop ended normally (`stop == "answered"`), that cites the
  roadmap, has no web sources, ran no web tool (`web.*`, `browser.*`) and raised no notice (a step limit, a cut-off,
  a contradiction).
- Matching: exact repeats only, for every embedder (final-review ruling). A hit needs a row of the same roadmap,
  mode and embedder whose `question_digest` equals this question's: the sha256 of `normalize(redact(question))`, so
  case, surrounding spaces and trailing `?!.` aside, the question must be the same. Embedding similarity never makes
  a hit: under bge-small-en-v1.5, contrasting questions ("no-cache" vs "no-store", "private" vs "public", one hour vs
  one minute) score 0.98 to 0.99, above any usable threshold. Semantic matching is deferred until an eval measures
  false hits. `store` still keeps the question's embedding, so such a matcher can be added without a migration.
- No question text is stored (D3: learner messages live only under the raw-message consent). A row keeps
  `question_digest` and the embedding of the same form; the answer is the sanitised reply text the learner saw,
  `sources` its roadmap sources. Cached answers are tutor-derived data, like session summaries: they are in the
  learner export (`memory_api`) and can outlive a session delete or raw-message consent being off for at most the TTL.
- Lifetime: `expire` (the retention step `expire-answer-cache`) removes rows older than `answer_cache_ttl_days`;
  `invalidate` removes a roadmap's rows when its ingestion settles (`ingest/handlers.settled_hook`) or the SDE
  roadmap is re-imported (`ingest/import_sde`); `purge_in` removes every row when the learner revokes
  personal-memory (purging facts) or raw-message consent (`memory_api.put_settings`), since an answer may restate
  its question; rows go with their roadmap by cascade.

Every function is sync and opens its own `session_scope`; a caller on an event loop runs it in a thread.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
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

WEB_NAMESPACES = frozenset({"web", "browser"})  # a turn that ran any of these tools is never stored
_TRAILING = "?!."


def normalize(question: str) -> str:
    """Lower-cased, surrounding whitespace and trailing `?`, `!` and `.` removed."""
    return question.strip().lower().rstrip(_TRAILING).strip()


def digest(question: str) -> str:
    """The sha256 hex of the normalized, redacted question: what a row keeps instead of the question."""
    return hashlib.sha256(normalize(redact(question)).encode("utf-8")).hexdigest()


def lookup(engine: Engine, embedder: Embedder, *, roadmap: str, mode: str, question: str,
           ttl_days: int | None = None) -> dict | None:
    """The cached answer for an exact repeat of `question`, `{"answer", "sources"}`, or None: the newest row of the
    same roadmap, mode and embedder with the same `digest`. Runs inside a `cache_lookup` span (kind `cache`)
    recording `hit`. With `ttl_days`, rows older than that are ignored (retention removes them later). A question
    with no words never hits."""
    with current_trace().span("cache_lookup", kind="cache") as span:
        span.set(hit=False)
        if not normalize(redact(question)):
            return None
        with session_scope(engine) as s:
            rm = get_roadmap_by_slug(s, roadmap)
            if rm is None:
                return None
            where = [AnswerCache.roadmap_id == rm.id, AnswerCache.mode == mode,
                     AnswerCache.embedder == embedder_name(embedder), AnswerCache.question_digest == digest(question)]
            if ttl_days is not None:
                where.append(AnswerCache.created_at >= datetime.now(timezone.utc) - timedelta(days=ttl_days))
            row = s.scalars(select(AnswerCache).where(*where)
                            .order_by(AnswerCache.created_at.desc(), AnswerCache.id).limit(1)).first()
            if row is None:
                return None
            span.set(hit=True)
            return {"answer": row.answer, "sources": list(row.sources or [])}


def store(engine: Engine, embedder: Embedder, *, roadmap: str, mode: str, question: str, answer: str,
          sources: list) -> None:
    """Keep `answer` for `question` (only its digest and its embedding are stored; the embedding is unused by
    `lookup` until a semantic matcher passes a false-hit eval). A question with no words (an all-zero vector has no
    direction), or an unknown roadmap, is not stored."""
    key = normalize(redact(question))
    vec = embedder.embed([key])[0] if key else None
    if vec is None or not any(vec):
        return
    with session_scope(engine) as s:
        rm = get_roadmap_by_slug(s, roadmap)
        if rm is None:
            return
        s.add(AnswerCache(id=uuid.uuid4(), roadmap_id=rm.id, mode=mode, question_digest=digest(question), embedding=vec,
                          embedder=embedder_name(embedder), answer=answer, sources=list(sources)))


def cacheable_turn(state: dict, inp: dict, history: list) -> bool:
    """A qa-mode first turn (empty history) of free text with no URL in it."""
    return (state.get("mode") == "qa" and not history and isinstance(inp.get("text"), str)
            and not text_urls(inp["text"]))


def ran_web_tool(tools: Iterable[str]) -> bool:
    """Whether any of `tools` (wire or canonical names) is a web tool: `web.*` (search, fetch) or `browser.*`."""
    return any(re.split(r"[._]", t, maxsplit=1)[0] in WEB_NAMESPACES for t in tools)  # as `toolloop.namespace`


def storable(result: Any, web: list, notice: str | None, tools: Iterable[str] = ()) -> bool:
    """The loop ended normally, cited the roadmap, used no web source, ran no web tool (`tools`: the names of the
    tools the turn called; an answer may rest on a page it does not cite) and raised no notice."""
    return (result.stop == "answered" and bool(result.sources) and not web and not notice
            and not ran_web_tool(tools))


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

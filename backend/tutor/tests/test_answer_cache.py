"""The answer cache (D12, plan decision B2): qa-mode first turns answered from an earlier identical question, over a
fake gateway and the fake model."""
import asyncio
import dataclasses
import hashlib
import json
import logging
import uuid

import pytest
from sqlalchemy import func, select, text as sql_text

from backend.core import fake_llm
from backend.core.fake_llm import FakeReply
from backend.tutor.db import session_scope
from backend.tutor.ingest import handlers
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.fetch import public_resolver
from backend.tutor.learner import store as learner_store
from backend.tutor.models import AnswerCache, Roadmap, TutorSession
from backend.tutor.settings import Settings, load_settings
from backend.tutor.tests.tutor_helpers import (
    FakeGateway,
    clear_memo,  # noqa: F401 (fixture)
    make_runtime,
    new_session,
    nodes,
    run,
)
from backend.tutor.tutor import answer_cache, retention
from backend.tutor.untrusted import wrap

pytestmark = pytest.mark.anyio

PASSAGE = {"chunk_id": "c1", "doc_id": "d1", "url": "https://roadmap.example/pods", "title": "Pods", "section": "",
           "text": "A pod is the smallest deployable unit.", "timestamp": None}
DEFS = [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
        for n in ("web__search", "kb__search", "web__fetch")]
K8S = "https://k8s.example/pods"
QUESTION = "What is a Pod?"
ANSWER = "A pod is the smallest deployable unit."


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gw():
    return FakeGateway(defs={"teacher": DEFS}, results={
        "kb__search": {"passages": [PASSAGE]},
        "web__search": {"data": {"results": [{"url": wrap(K8S), "title": wrap("Pods"), "snippet": wrap("Pods."),
                                              "engine": wrap("fake")}]}},
    })


def _runtime(engine, gw, settings=None):
    return make_runtime(engine, gateway=gw, url_resolver=public_resolver, settings=settings or Settings())


@pytest.fixture
def rt(engine, clear_memo, gw):  # noqa: F811
    return _runtime(engine, gw)


def _route():
    return FakeReply(json={"route": "question"})


def _kb_answer(text=ANSWER):
    """A teacher turn that searches the roadmap and answers citing the passage."""
    return [FakeReply(tool_uses=[("kb__search", {"query": "pods"})]), FakeReply(text=text, citations=[0])]


def _reply(events):
    [reply] = [e for e in events if e["type"] == "reply"]
    return reply


def _spans(events, name=None):
    spans = events[-1]["trace"]["spans"]
    return [s for s in spans if name is None or s["name"] == name]


def _teacher_requests():
    return [r for r in fake_llm.requests if r.get("tools")]


def _roadmap_id(engine, sid):
    with session_scope(engine) as s:
        return s.get(TutorSession, uuid.UUID(sid)).roadmap_id


def _slug(engine, sid):
    with session_scope(engine) as s:
        return s.get(Roadmap, _roadmap_id(engine, sid)).slug


def _rows(engine, rid):
    with session_scope(engine) as s:
        return list(s.scalars(select(AnswerCache).where(AnswerCache.roadmap_id == rid)))


def _next_session(engine, sid, mode="qa"):
    """End `sid` and open a new active session on the same roadmap."""
    with session_scope(engine) as s:
        old = s.get(TutorSession, uuid.UUID(sid))
        old.status = "ended"
        s.flush()
        row = TutorSession(roadmap_id=old.roadmap_id, mode=mode, status="active")
        s.add(row)
        s.flush()
        return str(row.id)


async def _values(rt, sid):
    return (await rt.graph.aget_state({"configurable": {"thread_id": sid}})).values


# --- the hit ----------------------------------------------------------------------------------------------

async def test_qa_first_turn_repeat_is_a_hit(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        first = await run(rt, sid, {"text": QUESTION})
    [miss] = _spans(first, "cache_lookup")
    assert miss["kind"] == "cache" and miss["hit"] is False
    [row] = _rows(engine, _roadmap_id(engine, sid))
    assert row.mode == "qa" and row.answer == _reply(first)["text"] and row.embedder == "HashEmbedder:64"
    sent = len(_teacher_requests())

    other = _next_session(engine, sid)
    with fake_llm.script([_route()]):  # only the coordinator may call the model (here its memo answers)
        events = await run(rt, other, {"text": QUESTION})
    assert len(_teacher_requests()) == sent  # no model call from the teacher
    [teacher] = _spans(events, "node:teacher")
    inside = [s for s in _spans(events)
              if teacher["start_ms"] <= s["start_ms"] <= teacher["start_ms"] + teacher["duration_ms"]]
    assert not [s for s in inside if s["kind"] == "llm"]
    [hit] = _spans(events, "cache_lookup")
    assert hit["kind"] == "cache" and hit["hit"] is True
    reply = _reply(events)
    assert reply.keys() == _reply(first).keys()  # the same event shape as a model reply
    assert reply["text"] == _reply(first)["text"] and reply["sources"] == _reply(first)["sources"]
    assert reply["sources"]["roadmap"] and reply["sources"]["web"] == [] and reply["notice"] is None
    assert nodes(events) == ["coordinator", "compact", "teacher"]
    values = await _values(rt, other)
    assert [m["role"] for m in values["messages"]] == ["user", "assistant"]
    assert values["messages"][0]["content"].endswith("\n\n" + QUESTION)
    assert values["messages"][1]["content"] == reply["text"] and values["notice"] is None
    assert len(_rows(engine, _roadmap_id(engine, sid))) == 1  # a hit stores nothing new


async def test_normalized_question_hits(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        first = await run(rt, sid, {"text": QUESTION})
    other = _next_session(engine, sid)
    sent = len(_teacher_requests())
    with fake_llm.script([_route()]):
        events = await run(rt, other, {"text": "  what is a pod  "})
    assert len(_teacher_requests()) == sent and _reply(events)["text"] == _reply(first)["text"]


async def test_another_question_misses_under_the_hash_embedder(engine, rt):
    """The hash embedder is a bag of words: a hit also needs the same question digest."""
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        await run(rt, sid, {"text": QUESTION})
    other = _next_session(engine, sid)
    sent = len(_teacher_requests())
    with fake_llm.script([_route(), *_kb_answer("Pods, reordered.")]):
        events = await run(rt, other, {"text": "a pod is what"})  # the same words, another question
    assert len(_teacher_requests()) == sent + 2 and _reply(events)["text"].startswith("Pods, reordered.")
    [lookup] = _spans(events, "cache_lookup")
    assert lookup["hit"] is False


class _OneDirection:
    """A stand-in for a semantic embedder that scores every pair of questions as near-identical (cosine 1.0), the way
    bge-small scores contrasting long questions (no-cache vs no-store measured 0.987)."""
    dim = 8

    def embed(self, texts):
        return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

    def embed_query(self, text):
        return self.embed([text])[0]


CONTRASTS = [
    ("Does the no-cache directive stop the browser from storing the response on disk at all?",
     "Does the no-store directive stop the browser from storing the response on disk at all?"),
    ("Should I set Cache-Control private on a page served behind a CDN?",
     "Should I set Cache-Control public on a page served behind a CDN?"),
    ("Is max-age=3600 one hour?", "Is max-age=60 one minute?"),
]


@pytest.mark.parametrize("asked,cached", CONTRASTS)
def test_close_vectors_of_another_question_never_hit(engine, asked, cached):
    """Exact repeats only, for every embedder: similarity alone (here 1.0) never makes a hit (final-review ruling)."""
    sid = new_session(engine, mode="qa")
    slug, emb = _slug(engine, sid), _OneDirection()
    answer_cache.store(engine, emb, roadmap=slug, mode="qa", question=cached, answer="the other answer",
                       sources=[PASSAGE])
    assert answer_cache.lookup(engine, emb, roadmap=slug, mode="qa", question=asked) is None
    hit = answer_cache.lookup(engine, emb, roadmap=slug, mode="qa", question=cached.upper() + "  ")
    assert hit is not None and hit["answer"] == "the other answer"  # the exact repeat still hits


async def test_close_vectors_miss_through_the_teacher(engine, clear_memo, gw):  # noqa: F811
    """The same through a turn: a semantic embedder's near-identical vectors do not serve another question's answer."""
    rt = make_runtime(engine, gateway=gw, url_resolver=public_resolver, settings=Settings(), embedder=_OneDirection())
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        await run(rt, sid, {"text": CONTRASTS[0][1]})
    other = _next_session(engine, sid)
    sent = len(_teacher_requests())
    with fake_llm.script([_route(), *_kb_answer("No-cache revalidates.")]):
        events = await run(rt, other, {"text": CONTRASTS[0][0]})
    assert len(_teacher_requests()) == sent + 2 and _reply(events)["text"].startswith("No-cache revalidates.")
    [lookup] = _spans(events, "cache_lookup")
    assert lookup["hit"] is False


# --- what is never cached -----------------------------------------------------------------------------------

@pytest.fixture
def memory(engine):
    """Personal-memory consent on and no facts; consent and facts restored afterwards."""
    def reset(consent):
        with session_scope(engine) as s:
            s.execute(sql_text("DELETE FROM learner_facts"))
            s.execute(sql_text("UPDATE learner_settings SET consent_personal = :v WHERE id = 1"), {"v": consent})
    with session_scope(engine) as s:
        s.execute(sql_text("INSERT INTO learner_settings (id) VALUES (1) ON CONFLICT DO NOTHING"))
        before = s.execute(sql_text("SELECT consent_personal FROM learner_settings WHERE id = 1")).scalar()
    reset(True)
    yield reset
    reset(before)


async def test_turn_with_recalled_facts_bypasses_the_cache(engine, rt, memory):
    """A context listing the learner's facts may tailor the answer: no lookup, no store (privacy ruling)."""
    sid = new_session(engine, mode="qa")
    learner_store.remember(engine, rt.deps.embedder, "Show examples in Go", "preference", _slug(engine, sid))
    with fake_llm.script([_route(), *_kb_answer()]):
        first = await run(rt, sid, {"text": QUESTION})
    assert _spans(first, "cache_lookup") == [] and _rows(engine, _roadmap_id(engine, sid)) == []
    other = _next_session(engine, sid)
    _store(engine, _slug(engine, sid))  # even a cached answer for this exact question is not used
    sent = len(_teacher_requests())
    with fake_llm.script(_kb_answer("Tailored again.")):  # the route is memoised from the first session
        events = await run(rt, other, {"text": QUESTION})
    assert _spans(events, "cache_lookup") == [] and len(_teacher_requests()) == sent + 2
    assert _reply(events)["text"].startswith("Tailored again.")
    assert len(_rows(engine, _roadmap_id(engine, sid))) == 1  # only the row put in by hand


async def test_consent_without_facts_caches_as_before(engine, rt, memory):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        first = await run(rt, sid, {"text": QUESTION})
    assert len(_rows(engine, _roadmap_id(engine, sid))) == 1
    other = _next_session(engine, sid)
    sent = len(_teacher_requests())
    with fake_llm.script([_route()]):
        events = await run(rt, other, {"text": QUESTION})
    assert len(_teacher_requests()) == sent and _reply(events)["text"] == _reply(first)["text"]
    [hit] = _spans(events, "cache_lookup")
    assert hit["hit"] is True


async def test_facts_are_recalled_once_per_turn(engine, rt, memory, monkeypatch):
    from backend.tutor.tutor import teacher

    calls = []
    real = teacher.recall
    monkeypatch.setattr(teacher, "recall", lambda *a, **k: calls.append(a) or real(*a, **k))
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        await run(rt, sid, {"text": QUESTION})
    assert len(calls) == 1


async def test_tutor_mode_never_cached(engine, rt):
    sid = new_session(engine, mode="tutor")
    with fake_llm.script([_route(), *_kb_answer()]):
        events = await run(rt, sid, {"text": QUESTION})
    assert _reply(events)["sources"]["roadmap"]
    assert _spans(events, "cache_lookup") == [] and _rows(engine, _roadmap_id(engine, sid)) == []


async def test_second_turn_never_cached(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        await run(rt, sid, {"text": QUESTION})
    sent = len(_teacher_requests())
    with fake_llm.script([_route(), *_kb_answer("Again, from the model.")]):
        events = await run(rt, sid, {"text": QUESTION})
    assert _spans(events, "cache_lookup") == [] and len(_teacher_requests()) == sent + 2
    assert _reply(events)["text"].startswith("Again, from the model.")
    with fake_llm.script([_route(), *_kb_answer("Eviction.")]):
        await run(rt, sid, {"text": "What is eviction?"})
    assert [r.question_digest for r in _rows(engine, _roadmap_id(engine, sid))] == [answer_cache.digest(QUESTION)]


async def test_action_turn_never_cached(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script(_kb_answer()):
        events = await run(rt, sid, {"action": "continue"})
    assert _spans(events, "cache_lookup") == [] and _rows(engine, _roadmap_id(engine, sid)) == []


async def test_question_with_url_never_cached(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        events = await run(rt, sid, {"text": f"What does {K8S} say about pods?"})
    assert _spans(events, "cache_lookup") == [] and _rows(engine, _roadmap_id(engine, sid)) == []


async def test_web_sourced_answer_not_stored(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), FakeReply(tool_uses=[("kb__search", {"query": "pods"}),
                                                         ("web__search", {"query": "pods"})]),
                          FakeReply(text=f"Pods. See {K8S}", citations=[0]),
                          FakeReply(json={"contradicts": False, "note": ""})]):
        events = await run(rt, sid, {"text": QUESTION})
    assert _reply(events)["sources"]["web"] and _reply(events)["sources"]["roadmap"]
    [lookup] = _spans(events, "cache_lookup")
    assert lookup["hit"] is False and _rows(engine, _roadmap_id(engine, sid)) == []


async def test_answer_after_an_uncited_web_tool_not_stored(engine, rt):
    """A web tool ran but the answer cites only the roadmap: the answer may still rest on the web page, so it is not
    stored (no web source is listed, yet the turn was not roadmap-only)."""
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), FakeReply(tool_uses=[("kb__search", {"query": "pods"}),
                                                         ("web__search", {"query": "pods"})]),
                          FakeReply(text="A pod is the smallest deployable unit.", citations=[0])]):
        events = await run(rt, sid, {"text": QUESTION})
    reply = _reply(events)
    assert reply["sources"]["roadmap"] and reply["sources"]["web"] == [] and reply["notice"] is None
    assert _rows(engine, _roadmap_id(engine, sid)) == []


async def test_failed_fact_recall_bypasses_the_cache(engine, rt, memory, monkeypatch, caplog):
    """If recalling facts fails (embedder or database error) the turn goes on with no facts, but the facts are
    unknown, so the turn neither reads nor feeds the cache."""
    from backend.tutor.tutor import teacher

    def broken(*a, **k):
        raise RuntimeError("embedder down")

    sid = new_session(engine, mode="qa")
    _store(engine, _slug(engine, sid))  # a cached answer for this exact question exists
    monkeypatch.setattr(teacher, "recall", broken)
    sent = len(_teacher_requests())
    with caplog.at_level(logging.WARNING, logger=teacher.__name__), \
            fake_llm.script([_route(), *_kb_answer("From the model.")]):
        events = await run(rt, sid, {"text": QUESTION})
    assert _reply(events)["text"].startswith("From the model.") and len(_teacher_requests()) == sent + 2
    assert _spans(events, "cache_lookup") == []
    assert len(_rows(engine, _roadmap_id(engine, sid))) == 1  # only the row put in by hand
    assert "learner facts recall failed: RuntimeError" in caplog.text
    sent_turn = _teacher_requests()[-1]["messages"][0]["content"]
    assert "Things the learner told you" not in str(sent_turn)


async def test_answer_without_roadmap_sources_not_stored(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), FakeReply(text="From memory.")]):
        await run(rt, sid, {"text": QUESTION})
    assert _rows(engine, _roadmap_id(engine, sid)) == []


async def test_answer_with_a_notice_not_stored(engine, rt):
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), FakeReply(tool_uses=[("kb__search", {"query": "pods"})]),
                          FakeReply(text="Pods are", citations=[0], stop_reason="max_tokens")]):
        events = await run(rt, sid, {"text": QUESTION})
    assert _reply(events)["notice"] and _rows(engine, _roadmap_id(engine, sid)) == []


def test_storable_and_cacheable_turn():
    @dataclasses.dataclass
    class Result:
        stop: str = "answered"
        sources: list = dataclasses.field(default_factory=lambda: [PASSAGE])

    assert answer_cache.storable(Result(), [], None)
    assert answer_cache.storable(Result(), [], None, ["kb__search", "kb.search", "learner__recall"])
    assert not answer_cache.storable(Result(stop="budget"), [], None)
    assert not answer_cache.storable(Result(sources=[]), [], None)
    assert not answer_cache.storable(Result(), [{"url": K8S}], None)
    assert not answer_cache.storable(Result(), [], "a notice")
    for web_tool in ("web__search", "web.search", "web__fetch", "web.fetch", "browser__navigate",
                     "browser.snapshot"):
        assert not answer_cache.storable(Result(), [], None, ["kb__search", web_tool]), web_tool
    qa = {"mode": "qa"}
    assert answer_cache.cacheable_turn(qa, {"text": QUESTION}, [])
    assert not answer_cache.cacheable_turn({"mode": "tutor"}, {"text": QUESTION}, [])
    assert not answer_cache.cacheable_turn(qa, {"text": QUESTION}, [{"role": "user", "content": "hi"}])
    assert not answer_cache.cacheable_turn(qa, {"action": "continue"}, [])
    assert not answer_cache.cacheable_turn(qa, {"text": f"see {K8S}"}, [])


def test_normalize():
    assert answer_cache.normalize("  What is a Pod?!. ") == "what is a pod"
    assert answer_cache.normalize("Why? Because.") == "why? because"


# --- settings ----------------------------------------------------------------------------------------------

def test_settings_defaults_and_env():
    d = Settings()
    assert d.answer_cache is True and d.answer_cache_ttl_days == 7
    s = load_settings({"ANSWER_CACHE": "false", "ANSWER_CACHE_TTL_DAYS": "3"})
    assert s.answer_cache is False and s.answer_cache_ttl_days == 3
    assert load_settings({"ANSWER_CACHE": "", "ANSWER_CACHE_TTL_DAYS": ""}).answer_cache is True


async def test_disabled_by_setting(engine, clear_memo, gw):  # noqa: F811
    settings = dataclasses.replace(Settings(), answer_cache=load_settings({"ANSWER_CACHE": "false"}).answer_cache)
    rt = _runtime(engine, gw, settings)
    sid = new_session(engine, mode="qa")
    with fake_llm.script([_route(), *_kb_answer()]):
        first = await run(rt, sid, {"text": QUESTION})
    other = _next_session(engine, sid)
    sent = len(_teacher_requests())
    with fake_llm.script(_kb_answer()):
        second = await run(rt, other, {"text": QUESTION})
    assert len(_teacher_requests()) == sent + 2  # answered by the model again
    assert _spans(first, "cache_lookup") == _spans(second, "cache_lookup") == []
    assert _rows(engine, _roadmap_id(engine, sid)) == []


# --- storage, redaction, invalidation, expiry ------------------------------------------------------------

def _store(engine, slug, question=QUESTION, answer=ANSWER, mode="qa"):
    answer_cache.store(engine, HashEmbedder(), roadmap=slug, mode=mode, question=question, answer=answer,
                       sources=[PASSAGE])


def test_row_holds_no_question_plaintext(engine):
    """D3: no learner text outside the raw-message consent. A row keeps only the question's digest and vector."""
    sid = new_session(engine, mode="qa")
    slug = _slug(engine, sid)
    question = "I am jane.doe@example.com. How do sidecars share volumes?"
    _store(engine, slug, question=question)
    assert not hasattr(AnswerCache, "question")
    with session_scope(engine) as s:
        [row] = s.execute(sql_text("SELECT * FROM answer_cache WHERE roadmap_id = :id"),
                          {"id": _roadmap_id(engine, sid)}).mappings().all()
    stored = " ".join(json.dumps(v, default=str) for k, v in row.items() if k != "embedding").lower()
    for word in ("jane", "example.com", "[email]", "sidecars", "share", "volumes"):
        assert word not in stored, word
    assert row["question_digest"] == answer_cache.digest(question)
    assert row["question_digest"] == hashlib.sha256(b"i am [email]. how do sidecars share volumes").hexdigest()
    hit = answer_cache.lookup(engine, HashEmbedder(), roadmap=slug, mode="qa",
                              question="i am jane.doe@example.com. how do sidecars share volumes")
    assert hit is not None and hit["answer"] == ANSWER and hit["sources"] == [PASSAGE]


def test_lookup_is_scoped_by_roadmap_mode_and_embedder(engine):
    sid, other = new_session(engine, mode="qa"), new_session(engine, mode="qa")
    slug = _slug(engine, sid)
    _store(engine, slug)
    look = lambda **kw: answer_cache.lookup(engine, **{"embedder": HashEmbedder(), "roadmap": slug,  # noqa: E731
                                                       "mode": "qa", "question": QUESTION, **kw})
    assert look()["answer"] == ANSWER
    assert look(roadmap=_slug(engine, other)) is None
    assert look(mode="tutor") is None
    assert look(embedder=HashEmbedder(dim=32)) is None  # another embedder's vectors are never compared
    assert look(roadmap="no-such-roadmap") is None


def test_wordless_question_is_neither_stored_nor_looked_up(engine):
    sid = new_session(engine, mode="qa")
    slug = _slug(engine, sid)
    _store(engine, slug, question="???")
    assert _rows(engine, _roadmap_id(engine, sid)) == []
    assert answer_cache.lookup(engine, HashEmbedder(), roadmap=slug, mode="qa", question="?!") is None


def test_rows_go_with_the_roadmap(engine):
    sid = new_session(engine, mode="qa")
    rid = _roadmap_id(engine, sid)
    _store(engine, _slug(engine, sid))
    with session_scope(engine) as s:
        s.execute(sql_text("DELETE FROM roadmaps WHERE id = :id"), {"id": rid})
    assert _rows(engine, rid) == []


def test_reingest_invalidates(engine):
    sid, other = new_session(engine, mode="qa"), new_session(engine, mode="qa")
    rid = _roadmap_id(engine, sid)
    _store(engine, _slug(engine, sid))
    _store(engine, _slug(engine, other))
    with session_scope(engine) as s:
        s.get(Roadmap, rid).status = "ingesting"  # re-ingested; it now settles
    handlers.settle(engine, rid)
    with session_scope(engine) as s:
        assert s.get(Roadmap, rid).status in ("ready", "ready_with_gaps")
    assert _rows(engine, rid) == []
    assert len(_rows(engine, _roadmap_id(engine, other))) == 1  # another roadmap's rows stay
    assert answer_cache.invalidate(engine, rid) == 0


def test_invalidate_counts(engine):
    sid = new_session(engine, mode="qa")
    _store(engine, _slug(engine, sid))
    _store(engine, _slug(engine, sid), question="What is eviction?")
    assert answer_cache.invalidate(engine, _roadmap_id(engine, sid)) == 2


def test_expire_after_ttl(engine):
    sid = new_session(engine, mode="qa")
    rid = _roadmap_id(engine, sid)
    _store(engine, _slug(engine, sid))
    _store(engine, _slug(engine, sid), question="What is eviction?")
    with session_scope(engine) as s:
        s.execute(sql_text("UPDATE answer_cache SET created_at = now() - interval '8 days' "
                           "WHERE roadmap_id = :id AND question_digest = :d"),
                  {"id": rid, "d": answer_cache.digest(QUESTION)})
        before = s.scalar(select(func.count()).select_from(AnswerCache))
    look = lambda **kw: answer_cache.lookup(engine, HashEmbedder(), roadmap=_slug(engine, sid), mode="qa",  # noqa: E731
                                            question=QUESTION, **kw)
    assert look() is not None and look(ttl_days=7) is None  # past the TTL a row is ignored before it is deleted
    assert answer_cache.expire(engine, 7) >= 1
    assert [r.question_digest for r in _rows(engine, rid)] == [answer_cache.digest("What is eviction?")]
    with session_scope(engine) as s:
        assert s.scalar(select(func.count()).select_from(AnswerCache)) < before


def test_retention_runs_expire_answer_cache(engine, monkeypatch, caplog):
    calls = []

    async def noop(*a, **k):
        return 0

    for name in ("end_idle_sessions", "reenqueue_uncurated", "drop_stale_threads", "sweep", "sweep_revoked"):
        monkeypatch.setattr(retention, name, noop)

    def spy(eng, ttl_days):
        calls.append((eng, ttl_days))
        raise RuntimeError("boom")

    monkeypatch.setattr(answer_cache, "expire", spy)

    async def one_pass():
        task = asyncio.create_task(retention.run_forever(engine, None, None, every_s=3600, answer_cache_ttl_days=3))
        # Wait for the warning, not for `calls`: `expire` runs in a worker thread, so `calls` fills before the step
        # fails, and cancelling then (a slow CI runner) cancels the step before its failure is logged.
        for _ in range(500):
            if "expire-answer-cache failed" in caplog.text:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING, logger=retention.__name__):
        asyncio.run(one_pass())
    assert calls == [(engine, 3)]
    assert "retention expire-answer-cache failed: RuntimeError" in caplog.text

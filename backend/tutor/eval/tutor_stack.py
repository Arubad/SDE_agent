"""The in-process tutor stack the tutor-side evals run: the real tutor graph, the real MCP gateway and the own MCP
servers, wired like `api.create_app`'s lifespan minus HTTP, over a committed fixture net (`fixtures/tutor_net/`, an
"HTTP caching" roadmap), the hash embedder, an in-memory Qdrant and the caller's (scratch) Postgres.

    async with tutor_stack(engine) as st:
        sid = await new_session(st, "qa")
        r = await run_turn(st, sid, {"text": "What does max-age do?"})
        await end_and_curate(st, sid)

Entering the stack ingests the roadmap inline (agent and summaries off, no workers); leaving it deletes the roadmap
(its sessions, jobs, progress and facts go with it by cascade) and stops the gateway. Entering also empties the
learner facts and `llm_memo` of the whole database (below), so the engine must point at a scratch database: its
name must start with one of SCRATCH_DB_PREFIXES (`common.scratch_engine`'s, or the test suite's), else ValueError
before anything is touched.

Replay determinism (a recording is keyed on the exact request): everything that reaches a model request is pinned.
- Document ids, and the chunk ids derived from them: ingestion, session creation and turns run under
  `common.deterministic_uuids()`. (The teacher's `kb.search` results reach the model as `search_result` blocks
  without ids; the pin covers any tool result that does carry them.) Each of those calls restarts the counter at
  1, so nothing may create a Document inside a session or a turn: its id would collide with the ingested ones.
- Learner fact ids (the curator's prompt lists `id: text`; `learner.recall` returns ids): while the stack is open,
  `learner.store` numbers new facts 1, 2, 3, ... and the fact table is emptied on entry, so the same steps give the
  same ids every run. Only that module's `uuid4` is rebound; the global one (the SDK uses it) stays random.
- The coordinator's (and quiz grading's) `llm_memo` is emptied on entry, so whether a call is memoised depends only
  on the steps of this stack, not on what ran before it in the same database (e.g. another `--split`).
- The roadmap slug is fixed (`EVAL_SLUG`) and the context block has no dates.
- Ingestion runs its resources in spec order (`requeue_in_spec_order`), so document ids and the index's point
  order, which breaks ties between equal search scores, are the same every run.

The fixture net's search table is matched loosely (`common.EvalSearch`): a model writes its own query,
so the entry sharing the most words with it is returned."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient
from sqlalchemy import Engine, delete, select, text
from sqlalchemy.orm import Session

from backend.core.trace import start_trace
from backend.tutor.db import session_scope
from backend.tutor.eval.common import SCRATCH_DB_PREFIX, EvalSearch, deterministic_uuids
from backend.tutor.ingest import handlers, service
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.index import PlatformIndex
from backend.tutor.ingest.net import Net, fixture_net
from backend.tutor.jobs import queue
from backend.tutor.jobs.worker import JobContext, PermanentError, process_tag
from backend.tutor.learner import store
from backend.tutor.mcp.build import build_gateway
from backend.tutor.models import Job, LearnerSettings, Resource, Roadmap, TutorSession
from backend.tutor.repo import create_roadmap
from backend.tutor.roadmap.spec import RoadmapSpec
from backend.tutor.settings import Settings
from backend.tutor.tutor.checkpoint import open_saver
from backend.tutor.tutor.curator import curate_session
from backend.tutor.tutor.graph import TutorDeps, build_tutor_graph
from backend.tutor.tutor.runtime import TutorRuntime, canonical_id
from backend.tutor.tutor.sessions import READY_STATUSES

HERE = Path(__file__).parent
EVAL_SLUG = "eval-http-caching"
TUTOR_NET = HERE / "fixtures" / "tutor_net"
EVAL_REGISTRY = HERE / "data" / "eval_servers.json"
SCRATCH_DB_PREFIXES = (SCRATCH_DB_PREFIX, "tutor_test_")  # `common.scratch_engine`'s and tests/conftest.py's


@dataclass
class Stack:
    engine: Engine
    runtime: TutorRuntime
    gateway: Any  # what the tutor and the jobs call: the real gateway, or `wrap_gateway(real)`
    index: PlatformIndex
    slug: str
    job_ctx: JobContext


@dataclass
class TurnResult:
    events: list[dict]
    reply: str | None  # the last `reply` event's text
    interrupt: Any | None  # the first `interrupt` event's value
    error: str | None  # the first `error` event's message
    trace: dict | None  # the `done` event's (redacted) trace summary
    nodes: list[str]
    tools: list[dict]  # the trace's tool spans: {"tool", "ok", "refused"}


# -- determinism -----------------------------------------------------------------------------------------
class _CountingUuid:
    """Stands in for the `uuid` module inside `learner.store` only: `uuid4()` counts up, the rest is `uuid`."""

    def __init__(self) -> None:
        self._next = itertools.count(1)

    def uuid4(self) -> uuid.UUID:
        return uuid.UUID(int=next(self._next))

    def __getattr__(self, name: str) -> Any:
        return getattr(uuid, name)


@contextlib.contextmanager
def _pinned_fact_ids():
    real = store.uuid
    store.uuid = _CountingUuid()
    try:
        yield
    finally:
        store.uuid = real


def _fresh_memory(engine: Engine) -> None:
    """No facts (pinned ids restart at 1) and no memoised classifications."""
    store.purge_facts(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM llm_memo"))


# -- the roadmap -----------------------------------------------------------------------------------------
def requeue_in_spec_order(s: Session, roadmap_id: uuid.UUID, spec: RoadmapSpec) -> None:
    """Re-enqueue the roadmap's queued `ingest_resource` jobs in spec order. `service.approve` enqueues them in
    the order an unordered SELECT returns the resources, which Postgres may serve by heap or by index; the order
    decides document ids (`deterministic_uuids` counts them) and the in-memory index's point order, which breaks
    ties between equal search scores, and the order of passages reaches the model."""
    order = {r.id: i for i, r in enumerate(r for st in spec.stages for r in st.resources)}
    jobs = s.scalars(select(Job).where(Job.roadmap_id == roadmap_id, Job.type == "ingest_resource",
                                       Job.status == "queued")).all()
    resources = [s.get(Resource, uuid.UUID(j.payload["resource_id"])) for j in jobs]
    for j in jobs:
        s.delete(j)
    s.flush()
    for res in sorted(resources, key=lambda r: (order.get(r.key, len(order)), r.key)):
        service.enqueue_ingest(s, res)


def eval_settings(database_url: str, net_root: Path, overrides: dict | None = None) -> Settings:
    """The evals' settings: the fixture net, an in-memory index, the hash embedder, no agent, summaries, workers,
    notes or answer cache, and the eval registry (no remote MCP server); `overrides` are applied over them."""
    return Settings(**{"database_url": database_url, "net_fixtures_dir": Path(net_root), "qdrant_url": ":memory:",
                       "embedder": "hash", "ingest_agent": False, "ingest_summaries": False, "ingest_workers": 0,
                       "mcp_registry": EVAL_REGISTRY, "notes_export": False, "answer_cache": False,
                       **(overrides or {})})


def eval_net(net_root: Path) -> Net:
    """The fixture net over `net_root`, its search table matched loosely (`EvalSearch`) when it has one."""
    net_root = Path(net_root)
    net = fixture_net(net_root)
    if (net_root / "search.json").is_file():
        net.search = EvalSearch(json.loads((net_root / "search.json").read_text(encoding="utf-8")))
    return net


def _create(engine: Engine, slug: str, net_root: Path) -> uuid.UUID:
    """Create and approve the fixture roadmap (agent off); its ingest jobs are queued, in spec order."""
    spec = RoadmapSpec.model_validate(json.loads((net_root / "roadmap.json").read_text(encoding="utf-8")))
    with session_scope(engine) as s:
        rm = create_roadmap(s, slug=slug, title=spec.title, source_text="eval")
        rm.status = "parsed"
        s.flush()
        service.approve(s, rm, spec, {}, agent=False)
        requeue_in_spec_order(s, rm.id, spec)
        return rm.id


def _ingest(ctx: JobContext, rid: uuid.UUID) -> None:
    with deterministic_uuids():
        status = handlers.ingest_roadmap(ctx, rid)
    if status not in READY_STATUSES:
        raise RuntimeError(f"the eval roadmap ended ingestion as {status!r}, not ready")


def _delete(engine: Engine, rid: uuid.UUID) -> None:
    with session_scope(engine) as s:
        s.execute(delete(Roadmap).where(Roadmap.id == rid))


@contextlib.asynccontextmanager
async def tutor_stack(engine: Engine, *, net_root: Path = TUTOR_NET, slug: str = EVAL_SLUG,
                      wrap_gateway: Callable[[Any], Any] | None = None,
                      settings_overrides: dict | None = None) -> AsyncIterator[Stack]:
    """The stack over `net_root` (pages.json, pages/, search.json and roadmap.json, a `RoadmapSpec`), its roadmap
    ingested as `slug`. `wrap_gateway(gateway)` returns what the tutor and the jobs call instead of the gateway
    (fault injection, recording). `settings_overrides` are `Settings` fields applied over the eval's own. The answer
    cache is off unless an override turns it on (only the cost eval does): a cached answer would skip the model
    requests the other suites' recordings expect."""
    database = engine.url.database or ""
    if not database.startswith(SCRATCH_DB_PREFIXES):
        raise ValueError(f"tutor_stack purges learner facts and llm_memo, so it runs only on a scratch database "
                         f"(a name starting with {' or '.join(SCRATCH_DB_PREFIXES)}), not {database!r}")
    net_root = Path(net_root)
    url = engine.url.render_as_string(hide_password=False)
    settings = eval_settings(url, net_root, settings_overrides)
    net = eval_net(net_root)
    embedder = HashEmbedder()
    index = PlatformIndex(QdrantClient(":memory:"), "eval_chunks", embedder)  # ingestion, own servers and tutor
    await asyncio.to_thread(_fresh_memory, engine)
    gateway = build_gateway(engine, net, index, embedder, settings, handlers.settled_hook(engine, settings))
    rid = None
    try:
        gateway.start()  # inside the try: a start that fails part-way is still stopped
        with _pinned_fact_ids():
            called = wrap_gateway(gateway) if wrap_gateway is not None else gateway
            job_ctx = JobContext(engine=engine, net=net, settings=settings, index=index, gateway=called,
                                 embedder=embedder)
            rid = await asyncio.to_thread(_create, engine, slug, net_root)
            await asyncio.to_thread(_ingest, job_ctx, rid)
            async with open_saver(url) as saver:
                deps = TutorDeps(engine=engine, gateway=called, index=index, embedder=embedder, settings=settings,
                                 saver=saver, enqueue=JobContext(engine=engine).enqueue, tracer_provider=None,
                                 url_resolver=net.fetcher.resolver, net=net)
                yield Stack(engine=engine, runtime=TutorRuntime(deps, build_tutor_graph(deps)), gateway=called,
                            index=index, slug=slug, job_ctx=job_ctx)
    finally:
        try:
            if rid is not None:
                await asyncio.to_thread(_delete, engine, rid)
        finally:
            gateway.stop()


# -- sessions and turns ----------------------------------------------------------------------------------
async def new_session(stack: Stack, mode: str = "tutor") -> str:
    """A new session on the stack's roadmap (ending the active one, whose curation is queued, not run)."""
    with deterministic_uuids():
        row = await stack.runtime.create_session(stack.slug, mode)
    return str(row.id)


def turn_result(events: list[dict]) -> TurnResult:
    replies = [e["text"] for e in events if e.get("type") == "reply"]
    interrupts = [e["value"] for e in events if e.get("type") == "interrupt"]
    errors = [e.get("message") for e in events if e.get("type") == "error"]
    done = [e for e in events if e.get("type") == "done"]
    trace = done[-1].get("trace") if done else None
    tools = [{"tool": s.get("tool"), "ok": s.get("ok"), "refused": bool(s.get("refused", False))}
             for s in (trace or {}).get("spans", []) if s.get("kind") == "tool"]
    return TurnResult(events=events, reply=replies[-1] if replies else None,
                      interrupt=interrupts[0] if interrupts else None, error=errors[0] if errors else None,
                      trace=trace, nodes=[e["name"] for e in events if e.get("type") == "node"], tools=tools)


async def run_turn(stack: Stack, session_id: str, turn: dict) -> TurnResult:
    """One turn (`{"text"}`, `{"action"}` or `{"resume"}`), all its events collected. It runs under a fresh
    `deterministic_uuids()` (counter back at 1), so the turn must not create a Document (see the module docstring)."""
    with deterministic_uuids():
        events = [e async for e in stack.runtime.run_turn(session_id, turn)]
    return turn_result(events)


# -- curation --------------------------------------------------------------------------------------------
def _claim(engine: Engine, key: str, worker_id: str) -> Job | None:
    """`queue.claim` for one job, by key: the queued job becomes `running` under `worker_id` (its backoff, if any,
    is not waited for)."""
    now = queue.clock()
    with Session(engine, expire_on_commit=False) as s:
        job = s.execute(select(Job).where(Job.key == key, Job.status == "queued")
                        .with_for_update(skip_locked=True)).scalar_one_or_none()
        if job is None:
            s.rollback()
            return None
        job.status, job.locked_by, job.locked_at, job.attempts, job.updated_at = (
            "running", worker_id, now, job.attempts + 1, now)
        s.commit()
        s.expunge(job)
        return job


def _curate(ctx: JobContext, session_id: str) -> float:
    sid = uuid.UUID(session_id)
    with session_scope(ctx.engine) as s:
        roadmap_id = s.get(TutorSession, sid).roadmap_id
    worker_id = f"eval-{process_tag()}"
    key = queue.job_key("curate_session", roadmap_id, str(sid))
    job = _claim(ctx.engine, key, worker_id)
    if job is None:
        with Session(ctx.engine) as s:
            status = s.execute(select(Job.status).where(Job.key == key)).scalar_one_or_none()
        if status is None:  # ending a session always queues its curation: something is wrong
            raise LookupError(f"no curate_session job for session {session_id}")
        return 0.0  # not queued any more (curated before, or running elsewhere)
    trace = start_trace("job:curate_session")
    try:
        with trace.span("job:curate_session", kind="step", job_id=job.id, attempt=job.attempts):
            result = curate_session(ctx, job)
    except Exception as e:
        queue.fail(ctx.engine, job.id, f"{type(e).__name__}: {e}", retryable=not isinstance(e, PermanentError),
                   worker_id=worker_id)
        raise
    queue.complete(ctx.engine, job.id, result, worker_id=worker_id)
    return float(trace.summary()["cost_usd"])


async def end_and_curate(stack: Stack, session_id: str) -> float:
    """End the session, then run its queued `curate_session` job inline through `stack.job_ctx` (claimed from the
    queue, so it ends `done`; a failure is recorded on the job and raised). Other sessions' jobs are left queued.
    Returns the curation's model cost in USD (0.0 when there was nothing left to run)."""
    session_id = canonical_id(session_id)
    await stack.runtime.end_session(session_id)
    return await asyncio.to_thread(_curate, stack.job_ctx, session_id)


def set_consent(engine: Engine, *, personal: bool, raw: bool) -> None:
    """The learner's consent (the singleton `learner_settings` row): personal memory facts, and keeping raw
    messages after curation."""
    with session_scope(engine) as s:
        row = s.get(LearnerSettings, 1)
        if row is None:
            row = LearnerSettings(id=1)
            s.add(row)
        row.consent_personal, row.consent_raw_messages = personal, raw
        row.updated_at = datetime.now(timezone.utc)

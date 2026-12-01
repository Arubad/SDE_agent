"""The eval harness (`eval/common.py`, `eval/tutor_stack.py`): the real tutor stack over the HTTP-caching fixture net,
the cost guard, provider switching, result files and the dev/test split. Fake provider, scratch database."""
from __future__ import annotations

import itertools
import json
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, delete, select

from backend.core import config, fake_llm, llm
from backend.core.fake_llm import FakeReply
from backend.core.llm_replay import ReplayMiss, request_key
from backend.tutor.db import session_scope
from backend.tutor.eval import common
from backend.tutor.eval.common import CostGuardAbort, llm_mode, run_configs, split_filter, write_results
from backend.tutor.eval.tutor_stack import (
    EVAL_REGISTRY,
    EVAL_SLUG,
    TUTOR_NET,
    end_and_curate,
    new_session,
    run_turn,
    set_consent,
    tutor_stack,
)
from backend.tutor.learner import store
from backend.tutor.mcp.registry import load_registry
from backend.tutor.models import Job, LearnerFact, LearnerSettings, Resource, Roadmap, TutorSession
from backend.tutor.settings import REPO_ROOT, Settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def restore_consent(engine):
    """Tests that set consent leave the singleton row as they found it (other tests update it in place)."""
    before = store.get_settings(engine)
    saved = None if before is None else (before.consent_personal, before.consent_raw_messages)
    yield
    with session_scope(engine) as s:
        if saved is None:
            s.execute(delete(LearnerSettings))
        else:
            row = s.get(LearnerSettings, 1)
            row.consent_personal, row.consent_raw_messages = saved


class _Recorder:
    """A delegating gateway wrapper that records every tool call's name."""

    def __init__(self, inner, calls: list):
        self._inner, self._calls = inner, calls

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def call(self, name, args, ctx):
        self._calls.append(name)
        return await self._inner.call(name, args, ctx)


def _kb_turn(query: str = "max-age") -> list[FakeReply]:
    """Route (question), one kb.search, then the answer."""
    return [FakeReply(json={"route": "question"}),
            FakeReply(tool_uses=[("kb__search", {"roadmap": EVAL_SLUG, "query": query})]),
            FakeReply(text="max-age is a freshness lifetime in seconds.")]


# --- the fixture net and the registry -------------------------------------------------------------------

def test_fixture_net_layout():
    pages = json.loads((TUTOR_NET / "pages.json").read_text())
    search = json.loads((TUTOR_NET / "search.json").read_text())
    spec = json.loads((TUTOR_NET / "roadmap.json").read_text())
    for entry in pages.values():
        words = len(re.sub(r"<[^>]+>", " ", (TUTOR_NET / "pages" / entry["file"]).read_text()).split())
        assert 300 <= words <= 500, (entry["file"], words)
    assert set(search) == {"general:http caching", "general:cache-control max-age", "general:etag vs last-modified",
                           "general:stale-while-revalidate"}
    resources = [r for st in spec["stages"] for r in st["resources"]]
    web = {r["url"] for hits in search.values() for r in hits}
    assert len(resources) == 6 and len(web) == 2 and len(pages) == 8
    assert {r["url"] for r in resources} | web == set(pages) and not web & {r["url"] for r in resources}
    skills = {sk["id"]: sk["prerequisites"] for st in spec["stages"] for sk in st["skills"]}
    assert skills == {"http-caching-basics": [], "cache-control": ["http-caching-basics"],
                      "validation-etags": ["cache-control"]}


def test_eval_registry_shares_the_policy_of_servers_json():
    """R3: the red-team checks read servers.json; the eval registry must enforce the same allow-lists and rules."""
    ours, prod = load_registry(EVAL_REGISTRY, {}), load_registry(Settings().mcp_registry, {})
    assert ours.agents == prod.agents
    assert (ours.deny, ours.ask) == (prod.deny, prod.ask)
    live = {s.namespace: s for s in ours.servers if s.enabled_default}
    assert set(live) == {"kb", "learner", "ingest", "web"} and all(s.transport == "inproc" for s in live.values())
    prod_own = {s.name: s for s in prod.servers if s.transport == "inproc"}
    assert {s.name: s for s in ours.servers if s.enabled_default}.keys() == prod_own.keys()
    for s in live.values():
        assert (s.target, s.timeout_s, s.tool_timeouts) == (prod_own[s.name].target, prod_own[s.name].timeout_s,
                                                           prod_own[s.name].tool_timeouts)


# --- common.py ------------------------------------------------------------------------------------------

def test_cost_guard_aborts(tmp_path):
    spent = iter([0.04, 0.04])
    with pytest.raises(CostGuardAbort):
        run_configs(["a", "b", "c"], lambda c: {"cost_usd": next(spent)}, provider="record", max_projected_usd=0.10,
                    log=lambda m: None)


def test_record_run_without_cost_is_an_error():
    """A live run whose result has no `cost_usd` would never trip the guard: refuse it. Replay may omit it."""
    with pytest.raises(KeyError, match="cost_usd"):
        run_configs(["a", "b"], lambda c: {"accuracy": 1.0}, provider="record", max_projected_usd=0.10,
                    log=lambda m: None)
    assert run_configs(["a"], lambda c: {}, provider="replay", max_projected_usd=0.10, log=lambda m: None) == {"a": {}}


def test_run_configs_runs_every_config_in_order_and_guards_only_record():
    seen = []

    def run(name):
        seen.append(name)
        return {"cost_usd": 1.0, "name": name}

    out = run_configs(["a", "b", "c"], run, provider="replay", max_projected_usd=0.01, log=lambda m: None)
    assert seen == ["a", "b", "c"] and list(out) == ["a", "b", "c"] and out["b"]["name"] == "b"
    assert list(run_configs(["a"], run, provider="record", max_projected_usd=None, log=lambda m: None)) == ["a"]
    logs = []
    run_configs(["x", "y"], lambda c: {"cost_usd": 0.01}, provider="record", max_projected_usd=1.0, log=logs.append)
    assert any("projected" in m for m in logs)


def test_moved_helpers_are_the_same_objects():
    from backend.tutor.eval import ingest_agent_eval as E

    for name in ("scratch_engine", "CostGuardAbort", "projected_total", "deterministic_uuids", "EvalSearch"):
        assert getattr(E, name) is getattr(common, name)


def test_tutor_stack_does_not_import_the_ingest_agent_eval():
    code = ("import sys, backend.tutor.eval.tutor_stack; "
            "sys.exit('backend.tutor.eval.ingest_agent_eval' in sys.modules)")
    assert subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT).returncode == 0
    assert common.projected_total(0.10, 1, 7) == pytest.approx(0.70)


def test_replay_mode_never_calls_foundry(monkeypatch, tmp_path):
    def boom():
        raise AssertionError("replay must never build a Foundry client")

    monkeypatch.setattr(llm, "_foundry_client", boom)
    monkeypatch.setattr(llm, "_foundry_async_client", boom)
    before = (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR)
    with llm_mode("replay", tmp_path):
        assert (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR) == ("replay", str(tmp_path))
        with pytest.raises(ReplayMiss):
            llm.haiku_json(system="s", prompt="p", schema={"title": "X", "type": "object", "properties": {}})
    assert (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR) == before


def test_llm_mode_restores_after_an_error(tmp_path):
    before = (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR)
    with pytest.raises(RuntimeError), llm_mode("record", tmp_path / "rec"):
        raise RuntimeError("x")
    assert (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR) == before


def test_write_results(tmp_path):
    js, md = write_results("routing", "test", {"accuracy": 1.0}, "# Routing\n", tmp_path / "out")
    assert re.fullmatch(r"routing_test_\d{8}T\d{6}Z\.json", js.name) and md.name == "routing_test_latest.md"
    assert json.loads(js.read_text()) == {"accuracy": 1.0} and md.read_text() == "# Routing\n"
    js, _ = write_results("x", "dev", {"at": datetime(2026, 12, 1, tzinfo=timezone.utc), "dir": tmp_path}, "",
                          tmp_path / "out")  # anything else JSON cannot hold is written as its str()
    assert json.loads(js.read_text()) == {"at": "2026-12-01 00:00:00+00:00", "dir": str(tmp_path)}


def test_write_results_in_the_same_second_keeps_both(tmp_path, monkeypatch):
    # Two runs that finish in the same second (a record then a replay, on a fast machine) must not overwrite each
    # other; the later one sorts last, as the readers of "the newest result" expect.
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 17, 41, 13, tzinfo=timezone.utc)

    monkeypatch.setattr(common, "datetime", Frozen)
    out = tmp_path / "out"
    first, _ = write_results("cost", "test", {"run": 1}, "", out)
    second, _ = write_results("cost", "test", {"run": 2}, "", out)
    third, _ = write_results("cost", "test", {"run": 3}, "", out)
    assert first.name == "cost_test_20261201T174113Z.json"
    assert [p.name for p in sorted(out.glob("cost_test_2*.json"))] == [first.name, second.name, third.name]
    assert [json.loads(p.read_text())["run"] for p in sorted(out.glob("cost_test_2*.json"))] == [1, 2, 3]


def test_split_filter():
    items = [{"id": "a", "split": "dev"}, {"id": "b", "split": "test"}, {"id": "c", "split": "test"}]
    assert [i["id"] for i in split_filter(items, "dev")] == ["a"]
    assert [i["id"] for i in split_filter(items, "test")] == ["b", "c"]
    assert split_filter(items, "all") == items
    with pytest.raises(ValueError):
        split_filter(items, "train")
    with pytest.raises(ValueError):
        split_filter([*items, {"id": "d"}], "all")  # every case must carry its split


# --- tutor_stack.py -------------------------------------------------------------------------------------

async def test_stack_ingests_and_answers(engine):
    async with tutor_stack(engine) as st:
        with session_scope(engine) as s:
            rm = s.scalars(select(Roadmap).where(Roadmap.slug == EVAL_SLUG)).one()
            assert rm.status == "ready"
            assert {r.status for r in s.scalars(select(Resource).where(Resource.roadmap_id == rm.id))} == {"done"}
        sid = await new_session(st, "qa")
        r = await run_turn(st, sid, {"text": "What does max-age do?"})
        assert r.reply and r.error is None and "teacher" in r.nodes and r.trace["cost_usd"] >= 0
        assert r.interrupt is None and r.events[-1]["type"] == "done"
    with session_scope(engine) as s:  # the stack cleans up after itself
        assert s.scalars(select(Roadmap).where(Roadmap.slug == EVAL_SLUG)).first() is None


async def test_wrap_gateway_sees_every_tool_call(engine):
    calls = []

    def wrap(gw):
        return _Recorder(gw, calls)

    async with tutor_stack(engine, wrap_gateway=wrap) as st:
        assert isinstance(st.gateway, _Recorder)
        sid = await new_session(st, "qa")
        with fake_llm.script(_kb_turn()):
            r = await run_turn(st, sid, {"text": "What does max-age do?"})
    assert calls == ["kb__search"]  # the teacher's kb.search went through the wrapper
    assert r.tools == [{"tool": "kb.search", "ok": True, "refused": False}]
    assert r.reply == "max-age is a freshness lifetime in seconds."


async def test_teacher_sees_only_the_own_servers(engine):
    async with tutor_stack(engine) as st:
        names = {d["name"] for d in await st.gateway.tool_defs("teacher")}
    assert names and all(n.split("__")[0] in ("kb", "web", "learner") for n in names), names


async def test_two_stacks_send_identical_model_requests(engine, monkeypatch):
    """Replay needs a run's requests to be the same every time: document (chunk) ids, the coordinator's memo and
    the slug are pinned by the harness. (The fake client numbers its tool-use ids process-wide, so its counter is
    restarted here; with record/replay those ids come from the recorded responses.)"""
    keys = []
    for _ in range(2):
        fake_llm.reset()
        monkeypatch.setattr(fake_llm, "_ids", itertools.count(1))
        async with tutor_stack(engine) as st:
            sid = await new_session(st, "qa")
            with fake_llm.script(_kb_turn()):
                r = await run_turn(st, sid, {"text": "What does max-age do?"})
        assert r.tools and r.tools[0]["ok"]
        keys.append([request_key(q) for q in fake_llm.requests])
    assert len(keys[0]) == 3 and keys[0] == keys[1]


async def test_settings_overrides_reach_the_stack(engine):
    async with tutor_stack(engine, settings_overrides={"tutor_max_steps": 3}) as st:
        assert st.runtime.deps.settings.tutor_max_steps == 3
        assert st.runtime.deps.settings.answer_cache is False  # the evals default the answer cache off (R1)
        assert st.job_ctx.settings is st.runtime.deps.settings
        assert st.runtime.deps.settings.mcp_registry == EVAL_REGISTRY
        assert st.slug == EVAL_SLUG
    async with tutor_stack(engine, settings_overrides={"answer_cache": True}) as st:
        assert st.runtime.deps.settings.answer_cache is True  # only the cost eval turns it on


async def test_end_and_curate_runs_the_sessions_curation(engine, restore_consent):
    set_consent(engine, personal=True, raw=False)
    row = store.get_settings(engine)
    assert (row.consent_personal, row.consent_raw_messages) == (True, False)
    async with tutor_stack(engine) as st:
        sid = await new_session(st, "qa")
        await run_turn(st, sid, {"text": "I write Go at work."})
        other = await new_session(st, "qa")  # ends `sid` too (its job is queued, not run by end_and_curate)
        await end_and_curate(st, other)
        with session_scope(engine) as s:
            ended = s.get(TutorSession, uuid.UUID(other))
            assert ended.status == "ended" and ended.curated_at is not None
            jobs = {j.payload["session_id"]: j.status for j in s.scalars(
                select(Job).where(Job.roadmap_id == ended.roadmap_id, Job.type == "curate_session"))}
        assert jobs == {other: "done", sid: "queued"}
        curated = {"title": "Go at work", "summary": "The learner asked about caching.", "resolved_weak_spots": [],
                   "facts": [{"kind": "preference", "text": "Writes Go at work", "replaces": None}]}
        with fake_llm.script([FakeReply(json=curated)]):  # the curator's one model call
            await end_and_curate(st, sid)
        with session_scope(engine) as s:
            assert s.get(TutorSession, uuid.UUID(sid)).curated_at is not None
            facts = [(f.id, f.text) for f in s.scalars(select(LearnerFact))]
        assert facts == [(uuid.UUID(int=1), "Writes Go at work")]  # the pinned id of the stack's first fact


async def test_end_and_curate_refuses_a_session_with_no_curation_job(engine):
    async with tutor_stack(engine) as st:
        sid = await new_session(st, "qa")
        await st.runtime.end_session(sid)
        with session_scope(engine) as s:
            s.execute(delete(Job).where(Job.type == "curate_session"))
        with pytest.raises(LookupError, match="no curate_session job"):
            await end_and_curate(st, sid)


async def test_stack_refuses_a_database_that_is_not_scratch(monkeypatch):
    """Entering a stack empties learner facts and llm_memo, so a real database is refused before anything runs."""
    purged = []
    monkeypatch.setattr(store, "purge_facts", lambda engine: purged.append(engine))
    real = create_engine("postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor")  # never connected
    try:
        with pytest.raises(ValueError, match="scratch database"):
            async with tutor_stack(real):
                pass
    finally:
        real.dispose()
    assert purged == []


async def test_fact_ids_are_pinned_per_stack(engine, restore_consent):
    """Fact ids reach model requests (the curator's prompt, `learner.recall` results), so each stack starts from
    an empty fact table and numbers its facts from 1."""
    set_consent(engine, personal=True, raw=False)
    ids = []
    for _ in range(2):
        async with tutor_stack(engine) as st:
            ids.append(store.remember(engine, st.runtime.deps.embedder, "I write Go at work", "preference",
                                      None)["id"])
            assert [f["id"] for f in store.list_facts(engine, None)] == [ids[-1]]
    assert ids[0] == ids[1]
    store.purge_facts(engine)

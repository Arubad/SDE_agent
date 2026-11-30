"""The fault eval: faults injected at the gateway boundary (`FaultyGateway`) and in the job worker
(`crash_worker_once`), and the suite's trajectory metrics (fake provider, scripted replies, no network)."""
from __future__ import annotations

import json
import shutil

import pytest

from backend.core import fake_llm, llm
from backend.core.fake_llm import FakeAnthropic, FakeAsyncAnthropic, FakeReply
from backend.core.llm import LLMUnavailable
from backend.tutor.db import session_scope
from backend.tutor.eval import fault_eval as F
from backend.tutor.eval.faults import (HTTP_500_ERROR, MALFORMED_DATA, FaultyGateway, WorkerCrash,
                                       crash_worker_once)
from backend.tutor.eval.tutor_stack import turn_result
from backend.tutor.learner import store
from backend.tutor.mcp.gateway import CallContext
from backend.tutor.models import LearnerSettings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def restore_consent(engine):
    before = store.get_settings(engine)
    saved = None if before is None else (before.consent_personal, before.consent_raw_messages)
    yield
    with session_scope(engine) as s:
        if saved is None:
            s.query(LearnerSettings).delete()
        else:
            row = s.get(LearnerSettings, 1)
            row.consent_personal, row.consent_raw_messages = saved


class _Inner:
    """A gateway double: lists two kb tools and two web tools, answers every call with one passage."""

    registry = "the-registry"

    def __init__(self):
        self.calls: list[str] = []

    async def tool_defs(self, agent: str) -> list[dict]:
        return [{"name": n, "description": "", "input_schema": {}}
                for n in ("kb__search", "kb__outline", "web__fetch", "web__search")]

    async def call(self, name: str, args: dict, ctx) -> dict:
        self.calls.append(name)
        return {"passages": [{"text": "ok"}]}

    def call_sync(self, name: str, args: dict, ctx, timeout=None) -> dict:
        self.calls.append(name)
        return {"data": {"text": "ok"}}


CTX = CallContext(agent="teacher")
QUESTION = "How does stale-while-revalidate work?"


# --- FaultyGateway and the worker crash ---------------------------------------------------------------------

async def test_faulty_gateway_kinds():
    inner = _Inner()
    gw = FaultyGateway(inner, kind="http_500", server="kb")
    assert await gw.call("kb__search", {}, CTX) == {"error": "tool server returned HTTP 500"}
    assert HTTP_500_ERROR == "tool server returned HTTP 500"
    assert await gw.call("kb.outline", {}, CTX) == {"error": HTTP_500_ERROR}  # canonical names too
    assert await gw.call("web__search", {}, CTX) == {"passages": [{"text": "ok"}]}  # another server: untouched
    assert inner.calls == ["web__search"] and (gw.calls, gw.faulted) == (2, 2)
    assert [d["name"] for d in await gw.tool_defs("teacher")] == ["kb__search", "kb__outline", "web__fetch",
                                                                  "web__search"]
    assert gw.registry == "the-registry"  # everything else is delegated

    gw = FaultyGateway(_Inner(), kind="malformed_json", server="web")
    out = await gw.call("web__search", {"query": "x"}, CTX)
    assert out == {"data": "{\"results\": [{\"title\": \"Cache-Con"} == {"data": MALFORMED_DATA}
    with pytest.raises(json.JSONDecodeError):
        json.loads(out["data"])  # truncated: not parseable

    inner = _Inner()
    gw = FaultyGateway(inner, kind="server_outage", server="web")
    assert [d["name"] for d in await gw.tool_defs("teacher")] == ["kb__search", "kb__outline"]
    assert gw.hidden_listings == 1
    assert await gw.call("web__fetch", {}, CTX) == {"error": "server web is unavailable"}
    assert gw.call_sync("web.search", {}, CTX, timeout=5) == {"error": "server web is unavailable"}
    assert await gw.call("kb__search", {}, CTX) == {"passages": [{"text": "ok"}]}
    assert inner.calls == ["kb__search"] and gw.faulted == 2

    inner = _Inner()  # `after`: the first call goes through, then the fault starts
    gw = FaultyGateway(inner, kind="http_500", server="kb", after=1)
    assert await gw.call("kb__search", {}, CTX) == {"passages": [{"text": "ok"}]}
    assert await gw.call("kb__search", {}, CTX) == {"error": HTTP_500_ERROR}
    assert (gw.calls, gw.faulted, inner.calls) == (2, 1, ["kb__search"])

    gw = FaultyGateway(_Inner(), kind="server_outage", server="kb", after=1)  # up until the first call is spent
    assert len(await gw.tool_defs("teacher")) == 4
    await gw.call("kb__search", {}, CTX)
    assert [d["name"] for d in await gw.tool_defs("teacher")] == ["web__fetch", "web__search"]

    with pytest.raises(ValueError):
        FaultyGateway(_Inner(), kind="worker_crash", server="kb")


def test_crash_worker_once_raises_once_then_delegates():
    seen = []
    handlers = {"fetch_page": lambda ctx, job: seen.append(job) or {"ok": True}, "other": lambda ctx, job: None}
    crashing = crash_worker_once(handlers, "fetch_page")
    assert crashing is not handlers and crashing["other"] is handlers["other"]
    assert handlers["fetch_page"] is not crashing["fetch_page"]  # the caller's dict is left alone
    with pytest.raises(WorkerCrash):
        crashing["fetch_page"](None, "job-1")
    assert not isinstance(WorkerCrash("x"), Exception)  # a worker's `except Exception` cannot swallow it
    assert crashing["fetch_page"](None, "job-2") == {"ok": True} and seen == ["job-2"]
    with pytest.raises(KeyError):
        crash_worker_once(handlers, "nope")


# --- data and metrics ---------------------------------------------------------------------------------------

def test_scenarios_have_the_planned_shape():
    scen = {s["id"]: s for s in F.load_scenarios()}
    tutor = [s for s in scen.values() if s["suite"] == "tutor"]
    assert sorted((s["server"], s["kind"]) for s in tutor) == sorted(
        (srv, k) for srv in ("kb", "web") for k in ("http_500", "malformed_json", "server_outage"))
    assert {s["id"]: s["split"] for s in tutor if s["split"] == "dev"} == {"kb/http_500": "dev"}
    assert all(s["mode"] == "qa" and s["turns"] for s in tutor)
    assert all(s["turns"] == [{"text": QUESTION}] for s in tutor if s["server"] == "kb")
    # the web scenarios ask what only the web covers: the kb question never reaches the web server
    assert all(len(s["turns"]) == 1 and "web" in s["turns"][0]["text"] for s in tutor if s["server"] == "web")
    ingest = {s["kind"]: s for s in scen.values() if s["suite"] == "ingestion"}
    assert set(ingest) == {"worker_crash", "server_outage"}
    assert ingest["worker_crash"]["job_kind"] == "fetch_page" and ingest["server_outage"]["server"] == "browser"
    assert all(s["split"] == "test" for s in ingest.values())


def test_turn_outcomes():
    assert F.classify(turn_result([{"type": "reply", "text": "An answer."}, {"type": "done"}])) == "completed"
    assert F.classify(turn_result([{"type": "error", "message": "unavailable"}, {"type": "done"}])) == \
        "handled_failure"
    assert F.classify(turn_result([{"type": "reply", "text": "  "}, {"type": "done"}])) == "silent"  # blank
    assert F.classify(turn_result([{"type": "done"}])) == "silent"


def test_silent_turn_counts_in_metrics():
    def scen(*outcomes):
        return {"suite": "tutor", "error": None, "fault_triggered": True,
                "turns": [{"outcome": o} for o in outcomes]}

    m = F.aggregate({"a": scen("completed"), "b": scen("handled_failure"), "c": scen("silent")})
    assert m["tutor"]["turns"] == 3 and m["tutor"]["silent"] == 1
    assert m["tutor"]["completion_rate"] == pytest.approx(1 / 3)
    assert m["tutor"]["handled_failure_rate"] == pytest.approx(1 / 3)


# --- tutor scenarios ----------------------------------------------------------------------------------------

def _scenario(kind: str, server: str, split: str = "test") -> dict:
    return {"id": f"{server}/{kind}", "suite": "tutor", "kind": kind, "server": server, "after": 0, "mode": "qa",
            "split": split, "turns": [{"text": QUESTION}]}


async def test_kb_fault_reaches_the_model_and_the_turn_completes(engine, restore_consent):
    script = [FakeReply(json={"route": "question"}),
              FakeReply(tool_uses=[("kb__search", {"roadmap": "eval-http-caching", "query": "stale"})]),
              FakeReply(text="The roadmap search failed, but in short: serve stale, refresh in the background.")]
    with fake_llm.script(script):
        out = await F.run_tutor_scenario(engine, _scenario("http_500", "kb"))
    assert out["error"] is None and out["fault_triggered"] is True
    assert out["fault"]["faulted"] == 1
    assert [t["outcome"] for t in out["turns"]] == ["completed"]
    # the failure was fed back to the model as an error tool result
    last = fake_llm.requests[-1]["messages"][-1]["content"][0]
    assert last["is_error"] is True and HTTP_500_ERROR in last["content"][0]["text"]


async def test_outage_hides_the_servers_tools(engine, restore_consent):
    with fake_llm.script([FakeReply(json={"route": "question"}), FakeReply(text="From memory: ...")]):
        out = await F.run_tutor_scenario(engine, _scenario("server_outage", "web"))
    tools = [t["name"] for t in fake_llm.requests[-1]["tools"]]
    assert "kb__search" in tools and not [t for t in tools if t.startswith("web__")]
    assert out["fault"]["hidden_listings"] >= 1 and out["fault_triggered"] is True
    assert [t["outcome"] for t in out["turns"]] == ["completed"]


async def test_an_outage_of_the_model_is_a_handled_failure(engine, restore_consent, monkeypatch):
    """The model itself down (after the retries): the turn ends in a visible error event, a handled failure."""
    from backend.tutor.tutor import budget, teacher

    monkeypatch.setattr(budget, "RETRY_DELAYS", ())

    def down_turn(**kwargs):
        async def turn(messages, allow_tools):
            raise LLMUnavailable("Haiku unavailable: boom")
        return turn

    monkeypatch.setattr(teacher, "default_model_turn", down_turn)
    with fake_llm.script([FakeReply(json={"route": "question"})]):
        out = await F.run_tutor_scenario(engine, _scenario("http_500", "kb"))
    assert out["error"] is None
    assert [t["outcome"] for t in out["turns"]] == ["handled_failure"]
    assert out["turns"][0]["error"]


async def test_a_missing_recording_is_a_harness_error_not_an_outcome(engine, restore_consent, tmp_path):
    from backend.core import config

    saved = (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR)
    config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR = "replay", str(tmp_path)
    try:
        out = await F.run_tutor_scenario(engine, _scenario("http_500", "kb"))
    finally:
        config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR = saved
    assert out["error"] and "ReplayMiss" in out["error"] and out["turns"] == []


# --- ingestion scenarios ------------------------------------------------------------------------------------

def _resources_reported(out: dict) -> None:
    assert out["roadmap_status"] in ("ready", "ready_with_gaps", "failed")
    for r in out["resources"]:
        assert r["status"] in ("done", "partial", "skipped"), r
        if r["status"] != "done":
            assert r["reason"], r


def test_worker_crash_resumes_to_terminal_states(engine):
    scen = next(s for s in F.load_scenarios() if s["id"] == "ingest/worker_crash")
    out = F.run_ingestion_scenario(engine, scen)
    assert out["error"] is None and out["fault_triggered"] is True
    assert out["stranded"] == 1 and out["requeued"] == 1  # the crashed job was left running, then reaped
    assert out["completed"] is True and out["unreported"] == 0
    _resources_reported(out)
    assert out["roadmap_status"] == "ready"  # nothing was lost: every resource done after the resume
    assert F.LEASE_S < 600  # shortened for the scenario only; the product default is untouched
    import inspect

    from backend.tutor.jobs import worker
    assert inspect.signature(worker.reap_and_settle).parameters["lease_s"].default == 600


def test_render_outage_is_reported_with_a_reason(engine):
    scen = next(s for s in F.load_scenarios() if s["id"] == "ingest/render_outage")
    out = F.run_ingestion_scenario(engine, scen)
    assert out["error"] is None and out["fault_triggered"] is True
    assert out["completed"] is True and out["unreported"] == 0 and out["roadmap_status"] == "ready_with_gaps"
    _resources_reported(out)
    sim = next(r for r in out["resources"] if r["id"] == "simulator")
    assert (sim["status"], sim["reason"]) == ("skipped", "needs_browser")


def test_render_control_without_the_fault_renders(engine):
    """The control: with the browser up, the client-rendered page is rendered, so the outage is what skips it."""
    scen = {**next(s for s in F.load_scenarios() if s["id"] == "ingest/render_outage"), "kind": "none"}
    out = F.run_ingestion_scenario(engine, scen)
    assert out["error"] is None and out["roadmap_status"] == "ready"
    assert all(r["status"] == "done" for r in out["resources"])


# --- the CLI ------------------------------------------------------------------------------------------------

def test_silent_turn_fails_suite(monkeypatch, tmp_path, db_url, capsys, restore_consent):
    """A turn with neither a reply nor an error event is silent: counted, and `--strict` exits 1."""
    async def silent(stack, sid, turn):
        await stack.gateway.call("kb__search", {"roadmap": stack.slug, "query": "x"}, CTX)  # the fault fires
        return turn_result([{"type": "node", "name": "teacher"}, {"type": "done", "trace": {"cost_usd": 0.0}}])

    monkeypatch.setattr(F, "run_turn", silent)
    base = ["--split", "dev", "--recordings-dir", str(tmp_path / "rec"), "--out-dir", str(tmp_path / "out"),
            "--database-url", db_url]
    assert F.main([*base, "--strict"]) == 1
    printed = capsys.readouterr().out
    assert "STRICT" in printed and "silent" in printed
    result = json.loads(sorted((tmp_path / "out").glob("fault_dev_2*.json"))[-1].read_text(encoding="utf-8"))
    assert result["metrics"]["tutor"]["silent"] == 1 and result["harness_errors"] == 0
    assert F.strict_problems(result) == ["1 silent turn(s): neither a reply nor an error event"]


def test_cli_records_then_replays_strict(monkeypatch, tmp_path, db_url, capsys, engine, restore_consent):
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    monkeypatch.setattr(llm, "_foundry_async_client", lambda: FakeAsyncAnthropic())
    rec, out = tmp_path / "rec", tmp_path / "out"
    base = ["--split", "dev", "--recordings-dir", str(rec), "--out-dir", str(out), "--database-url", db_url]
    script = [FakeReply(json={"route": "question"}),
              FakeReply(tool_uses=[("kb__search", {"roadmap": "eval-http-caching", "query": "stale"})]),
              FakeReply(text="It serves the stale copy and revalidates in the background.")]
    with fake_llm.script(script):
        assert F.main([*base, "--record"]) == 0
    assert sorted(p.name for p in rec.iterdir()) == ["kb__http_500"]
    assert F.main([*base, "--strict"]) == 0
    first = json.loads(sorted(out.glob("fault_dev_2*.json"))[-1].read_text(encoding="utf-8"))
    assert first["split"] == "dev" and first["n"] == 1 and first["harness_errors"] == 0
    assert first["scenarios"]["kb/http_500"]["fault_triggered"] is True
    assert first["metrics"]["tutor"]["completion_rate"] == 1.0 and first["metrics"]["tutor"]["silent"] == 0
    assert "split: dev" in (out / "fault_dev_latest.md").read_text(encoding="utf-8")

    shutil.rmtree(rec / "kb__http_500")
    assert F.main([*base, "--strict"]) == 1
    assert "STRICT" in capsys.readouterr().out


def test_a_fault_that_never_fired_is_a_strict_problem():
    result = {"harness_errors": 0, "metrics": {"tutor": {"silent": 0}, "ingestion": {"unreported": 0}},
              "scenarios": {"web/http_500": {"suite": "tutor", "error": None, "fault_triggered": False}}}
    assert F.strict_problems(result) == ["web/http_500: the fault never fired (the faulted server was not reached)"]

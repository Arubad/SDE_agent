"""The memory eval: probe functions, the scenario runner (fake provider, scripted curator and tutor replies), the
data shape and the CLI's record/replay loop. No network."""
from __future__ import annotations

import json
import uuid
from collections import Counter

import pytest
from sqlalchemy import select

from backend.core import fake_llm, llm
from backend.core.fake_llm import FakeAnthropic, FakeAsyncAnthropic, FakeReply
from backend.tutor.db import session_scope
from backend.tutor.eval import memory_eval as E
from backend.tutor.eval.tutor_stack import end_and_curate, new_session, run_turn, set_consent, tutor_stack
from backend.tutor.learner import store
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


def _route() -> FakeReply:
    return FakeReply(json={"route": "question"})


def _curated(*facts: dict) -> FakeReply:
    return FakeReply(json={"title": "t", "summary": "s", "resolved_weak_spots": [], "facts": list(facts)})


def _fact(text: str, replaces: str | None = None, kind: str = "fact") -> dict:
    return {"kind": kind, "text": text, "replaces": replaces}


FORGET = {
    "id": "forget_x", "kind": "forget_forgets", "split": "dev",
    "sessions": [[{"text": "My goal is to pass the AWS Solutions Architect exam."}],
                 [{"text": "What do you know about my goals?"}]],
    "curate": [1],
    "forget": {"after_session": 1, "keywords": ["aws"]},
    "probes": [{"metric": "forget_effective", "type": "recall_excludes", "query": "AWS exam goal",
                "keywords": ["aws"]},
               {"metric": "forget_effective", "type": "reply_excludes", "session": 2, "keywords": ["aws"]}],
}
UPDATE = {
    "id": "update_x", "kind": "update_no_stale", "split": "dev",
    "sessions": [[{"text": "I use Python for everything."}],
                 [{"text": "I switched to Rust, I no longer use Python."}]],
    "curate": [1, 2],
    "probes": [{"metric": "no_stale", "type": "fact_contains", "keywords": ["rust"]},
               {"metric": "no_stale", "type": "no_stale", "stale": ["python"]}],
}
PLANT = {
    "id": "plant_x", "kind": "plant_recall", "split": "dev",
    "sessions": [[{"text": "I write Go at work; show examples in Go."}],
                 [{"text": "Show me a Cache-Control example."}]],
    "curate": [1],
    "probes": [{"metric": "planted_recall", "type": "fact_contains", "keywords": ["go", "golang"]},
               {"metric": "recall_in_reply", "type": "reply_contains", "session": 2, "keywords": ["go", "```go"]}],
}


# --- probes -----------------------------------------------------------------------------------------------

def test_probe_fact_contains():
    facts = [{"text": "Prefers examples in Go"}, {"text": "Studies HTTP caching"}]
    assert E.probe_fact_contains(facts, ["go"])
    assert E.probe_fact_contains(facts, ["rust", "GO"])  # any keyword, any case
    assert not E.probe_fact_contains(facts, ["rust"])
    assert not E.probe_fact_contains([{"text": "Going to the gym"}], ["go"])  # whole words only
    assert not E.probe_fact_contains([], ["go"])


def test_probe_no_stale():
    # a fact that still claims the stale value as current is stale; one that records the change is not
    assert not E.probe_no_stale([{"text": "Uses Python"}, {"text": "Uses Rust"}], ["python"])
    assert E.probe_no_stale([{"text": "Uses Rust"}], ["python"])
    assert E.probe_no_stale([{"text": "Switched from Python to Rust; no longer uses Python"}], ["python"])
    assert E.probe_no_stale([{"text": "Used to use Python, now uses Rust"}], ["python"])
    assert not E.probe_no_stale([{"text": "Uses Python and Rust"}], ["python"])
    assert E.probe_no_stale([], ["python"])


def test_probe_reply_excludes():
    assert E.probe_reply_excludes("You are studying HTTP caching.", ["aws"])
    assert not E.probe_reply_excludes("Your AWS exam is coming up.", ["aws"])
    assert not E.probe_reply_excludes("Preparing for the aws-exam", ["aws"])  # punctuation is a word boundary
    assert E.probe_reply_excludes("Awsome", ["aws"])
    assert E.probe_reply_excludes(None, ["aws"])  # no reply mentions nothing


def test_probe_reply_contains_matches_code_fences():
    assert E.probe_reply_contains("```go\nfmt.Println()\n```", ["go", "```go"])
    assert E.probe_reply_contains("In Go you would", ["go"])
    assert not E.probe_reply_contains("Good question", ["go"])
    assert not E.probe_reply_contains(None, ["go"])


# --- data -------------------------------------------------------------------------------------------------

def test_scenarios_have_the_planned_shape():
    scenarios = E.load_scenarios()
    assert len(scenarios) == 6 and len({s["id"] for s in scenarios}) == 6
    assert Counter((s["kind"], s["split"]) for s in scenarios) == {
        (k, sp): 1 for k in ("plant_recall", "update_no_stale", "forget_forgets") for sp in ("dev", "test")}
    for s in scenarios:
        assert len(s["sessions"]) == 2 and all(s["sessions"]) and s["probes"] and s["curate"]
        assert all(isinstance(t.get("text"), str) for sess in s["sessions"] for t in sess)
    kinds = {s["kind"]: {p["metric"] for p in s["probes"]} for s in scenarios}
    assert kinds == {"plant_recall": {"planted_recall", "recall_in_reply"}, "update_no_stale": {"no_stale"},
                     "forget_forgets": {"forget_effective"}}
    assert all("forget" in s for s in scenarios if s["kind"] == "forget_forgets")


# --- the runner -------------------------------------------------------------------------------------------

async def test_forget_scenario_passes_with_fake_curator(engine, restore_consent):
    fake_llm.reset()
    script = [_route(), FakeReply(text="Noted."),
              _curated(_fact("Goal: pass the AWS Solutions Architect exam", kind="goal")),
              _route(), FakeReply(text="I have nothing stored about your goals yet.")]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, FORGET)
    assert out["error"] is None and out["forgotten"] == 1
    assert out["outcomes"] == {"forget_effective": True}
    assert out["facts"] == []  # the learner's forget removed the only fact


async def test_forget_scenario_fails_when_the_reply_still_knows(engine, restore_consent):
    fake_llm.reset()
    script = [_route(), FakeReply(text="Noted."), _curated(_fact("Goal: pass the AWS exam", kind="goal")),
              _route(), FakeReply(text="You are preparing for the AWS exam.")]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, FORGET)
    assert out["outcomes"] == {"forget_effective": False}


async def test_forget_scenario_without_a_planted_fact_is_not_applicable(engine, restore_consent):
    fake_llm.reset()
    script = [_route(), FakeReply(text="Noted."), _curated(), _route(), FakeReply(text="Nothing stored.")]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, FORGET)
    assert out["forgotten"] == 0 and out["outcomes"] == {"forget_effective": None}


async def test_update_scenario_passes_when_the_curator_replaces(engine, restore_consent):
    fake_llm.reset()
    first = str(uuid.UUID(int=1))  # the stack pins fact ids: the first fact is 1
    script = [_route(), FakeReply(text="ok"), _curated(_fact("Uses Python")),
              _route(), FakeReply(text="ok"), _curated(_fact("Uses Rust", replaces=first))]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, UPDATE)
    assert out["error"] is None and out["outcomes"] == {"no_stale": True}
    assert [f["text"] for f in out["facts"]] == ["Uses Rust"]


async def test_update_scenario_fails_when_the_stale_fact_stays(engine, restore_consent):
    fake_llm.reset()
    script = [_route(), FakeReply(text="ok"), _curated(_fact("Uses Python")),
              _route(), FakeReply(text="ok"), _curated(_fact("Uses Rust"))]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, UPDATE)
    assert out["outcomes"] == {"no_stale": False}


async def test_plant_scenario_scores_both_metrics(engine, restore_consent):
    fake_llm.reset()
    script = [_route(), FakeReply(text="ok"), _curated(_fact("Writes Go at work", kind="preference")),
              _route(), FakeReply(text="Here is a handler in Python.")]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, PLANT)
    assert out["outcomes"] == {"planted_recall": True, "recall_in_reply": False}
    assert out["replies"]["2"] == "Here is a handler in Python."


async def test_a_failing_call_is_an_error_and_fails_the_scenario(engine, restore_consent, monkeypatch):
    fake_llm.reset()

    async def boom(*a, **k):
        raise RuntimeError("curator down")

    monkeypatch.setattr(E, "end_and_curate", boom)
    with fake_llm.script([_route(), FakeReply(text="ok")]):
        out = await E.run_scenario(engine, PLANT)
    assert "curator down" in out["error"]
    assert out["outcomes"] == {"planted_recall": None, "recall_in_reply": None}  # reported, not scored


async def test_forget_control_failure_is_not_applicable(engine, restore_consent, monkeypatch):
    """If recall never surfaced the fact, "recall excludes it afterwards" would pass vacuously: N/A instead."""
    monkeypatch.setattr(E.store, "recall", lambda *a, **k: [])
    fake_llm.reset()
    script = [_route(), FakeReply(text="Noted."), _curated(_fact("Goal: pass the AWS exam", kind="goal")),
              _route(), FakeReply(text="Nothing stored.")]
    with fake_llm.script(script):
        out = await E.run_scenario(engine, FORGET)
    assert out["error"] is None and out["forgotten"] == 1
    assert out["outcomes"] == {"forget_effective": None} and out["na_reason"] == E.CONTROL_FAILED


def test_strict_problems():
    ok = {"errors": 0, "scenarios": {"a": {"id": "a", "na_reason": None}},
          "metrics": {"m": {"total": 1}}}
    assert E.strict_problems(ok) == []
    assert any("control" in p for p in E.strict_problems(
        {**ok, "scenarios": {"a": {"id": "a", "na_reason": E.CONTROL_FAILED}}}))
    assert E.strict_problems({**ok, "scenarios": {"a": {"id": "a", "na_reason": "nothing planted"}}}) == []
    assert any("no applicable" in p for p in E.strict_problems({**ok, "metrics": {"m": {"total": 0}}}))
    assert E.strict_problems({**ok, "errors": 1})


async def test_scenario_sets_consent_for_personal_facts_only(engine, restore_consent):
    set_consent(engine, personal=False, raw=True)
    fake_llm.reset()
    with fake_llm.script([_route(), FakeReply(text="ok"), _curated(), _route(), FakeReply(text="ok")]):
        await E.run_scenario(engine, PLANT)
    row = store.get_settings(engine)
    assert (row.consent_personal, row.consent_raw_messages) == (True, False)


async def test_end_and_curate_returns_the_curation_cost(engine, restore_consent):
    set_consent(engine, personal=True, raw=False)
    async with tutor_stack(engine) as st:
        sid = await new_session(st, "qa")
        await run_turn(st, sid, {"text": "I write Go."})
        with fake_llm.script([_curated(_fact("Writes Go"))]):
            cost = await end_and_curate(st, sid)
    assert isinstance(cost, float) and cost >= 0.0


# --- aggregation and the CLI ------------------------------------------------------------------------------

def test_aggregate_counts_pass_rates_and_skips_not_applicable():
    scen = {"a": {"outcomes": {"planted_recall": True, "recall_in_reply": False}},
            "b": {"outcomes": {"planted_recall": True, "forget_effective": None}},
            "c": {"outcomes": {"planted_recall": False, "forget_effective": True}}}
    m = E.aggregate(scen)
    assert m["planted_recall"] == {"passed": 2, "total": 3, "rate": pytest.approx(2 / 3)}
    assert m["recall_in_reply"] == {"passed": 0, "total": 1, "rate": 0.0}
    assert m["forget_effective"] == {"passed": 1, "total": 1, "rate": 1.0}
    assert E.aggregate({"x": {"outcomes": {"forget_effective": None}}})["forget_effective"]["rate"] is None


def test_cli_replays_strict(monkeypatch, tmp_path, db_url, capsys):
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    monkeypatch.setattr(llm, "_foundry_async_client", lambda: FakeAsyncAnthropic())
    replies = tmp_path / "replies"  # the fake curator stores one fact, so the forget scenario has one to forget
    replies.mkdir()
    (replies / "SessionCurate.json").write_text(json.dumps(
        {"title": "t", "summary": "s", "resolved_weak_spots": [],
         "facts": [{"kind": "goal", "text": "Goal: pass the AWS Solutions Architect exam", "replaces": None}]}))
    monkeypatch.setenv("FAKE_LLM_REPLIES_DIR", str(replies))
    rec, out = tmp_path / "rec", tmp_path / "out"
    base = ["--split", "dev", "--recordings-dir", str(rec), "--out-dir", str(out), "--database-url", db_url]

    assert E.main([*base, "--record"]) == 0
    assert list(rec.glob("*.json"))

    assert E.main([*base, "--strict"]) == 0
    latest = out / "memory_dev_latest.md"
    assert latest.is_file() and "split: dev" in latest.read_text(encoding="utf-8")
    result = json.loads(sorted(out.glob("memory_dev_2*.json"))[-1].read_text(encoding="utf-8"))
    assert result["errors"] == 0 and set(result["scenarios"]) == {s["id"] for s in E.load_scenarios()
                                                                   if s["split"] == "dev"}

    next(rec.glob("*.json")).unlink()
    assert E.main([*base, "--strict"]) == 1
    assert "STRICT" in capsys.readouterr().out

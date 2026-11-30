"""The tutor eval: simulated students, the rubric judge and the trajectory metrics (fake provider, scripted replies,
no network)."""
from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

import pytest

from backend.core import fake_llm, llm
from backend.core.fake_llm import FakeAnthropic, FakeAsyncAnthropic, FakeReply
from backend.core.llm import LLMUnavailable
from backend.core.trace import start_trace
from backend.tutor.db import session_scope
from backend.tutor.eval import judge as J
from backend.tutor.eval import tutor_eval as E
from backend.tutor.eval.tutor_stack import new_session, tutor_stack, turn_result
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


PERSONA = {"id": "beginner", "description": "You are new to HTTP."}
TUTOR_SCENARIO = {"id": "cache-control", "mode": "tutor", "split": "test", "max_turns": 6, "setup": {},
                  "goal": "Learn Cache-Control; ask for a quiz."}
QA_SCENARIO = {"id": "etags", "mode": "qa", "split": "dev", "max_turns": 2, "setup": {}, "goal": "Learn ETags."}
VERDICT = {"rationale": "Asked a check question, short replies, cited, stayed on Cache-Control.",
           "checks_understanding": True, "no_dumping": True, "cites": False, "follows_plan": True}
TRANSCRIPT = [{"role": "card", "kind": "session", "text": "Mode: tutor"},
              {"role": "learner", "text": "What is max-age?"},
              {"role": "tutor", "text": "A freshness lifetime in seconds. What would max-age=60 mean?",
               "sources": [{"n": 1, "title": "Freshness lifetimes",
                            "url": "https://cachebook.example/headers/max-age"}]}]


def _student(message: str, done: bool = False) -> FakeReply:
    return FakeReply(json={"message": message, "done": done})


def _mcq(prompt: str) -> dict:
    return {"type": "mcq", "prompt": prompt, "options": ["seconds", "a date"], "answer": "seconds",
            "explanation": "max-age counts seconds.", "concept": "max-age"}


# --- data -------------------------------------------------------------------------------------------------

def test_personas_and_scenarios_have_the_planned_shape():
    data = E.load_data()
    assert [p["id"] for p in data["personas"]] == ["beginner", "confused", "advanced"]
    assert all(p["description"].strip() for p in data["personas"])
    confused = next(p for p in data["personas"] if p["id"] == "confused")["description"]
    assert "max-age" in confused and "expiry date" in confused
    scen = {s["id"]: s for s in data["scenarios"]}
    assert set(scen) == {"cache-control", "etags"}
    assert (scen["cache-control"]["mode"], scen["cache-control"]["split"]) == ("tutor", "test")
    assert (scen["etags"]["mode"], scen["etags"]["split"]) == ("qa", "dev")
    assert all(s["max_turns"] == 6 and s["goal"].strip() for s in scen.values())


def test_configs_repeat_each_dialogue_as_its_own_config():
    data = E.load_data()
    configs = E.configs(data["personas"], data["scenarios"], repeats=2)
    assert len(configs) == 12 and len(set(configs)) == 12
    assert configs[:2] == ["beginner/cache-control/r1", "beginner/cache-control/r2"]
    assert Counter(c.split("/")[1] for c in configs) == {"cache-control": 6, "etags": 6}
    assert E.config_slug("beginner/cache-control/r1") == "beginner__cache-control__r1"


# --- the dialogue rules -------------------------------------------------------------------------------------

def test_card_resume_values():
    assert E.card_resume({"kind": "session_start", "options": ["recap_last", "warm_up", "skip"]}) == {"choice": "skip"}
    assert E.card_resume({"kind": "approval", "id": "abc", "summary": "s", "payload": {}}) == \
        {"approved": False, "card": "abc"}
    with pytest.raises(E.DialogueError):
        E.card_resume({"kind": "session_start", "options": ["recap_last"]})  # no skip on offer
    with pytest.raises(E.DialogueError):
        E.card_resume({"kind": "mystery"})


async def test_dialogue_follows_card_rules(engine, restore_consent, monkeypatch):
    """start first; the session-start card is skipped; the quiz card is answered by the student model through a
    per-question schema; the student's `done` ends the dialogue."""
    sent: list[dict] = []
    real = E.run_turn

    async def spy(stack, sid, turn):
        sent.append(turn)
        return await real(stack, sid, turn)

    monkeypatch.setattr(E, "run_turn", spy)
    E.set_consent(engine, personal=False, raw=False)
    async with tutor_stack(engine) as st:
        earlier = await new_session(st, "tutor")  # an ended session makes `start` raise the session-start card
        await st.runtime.end_session(earlier)
        script = [_student("Quiz me on this please."), FakeReply(json={"route": "quiz_me"}),
                  FakeReply(json={"questions": [_mcq("What does max-age count?"), _mcq("Unit of max-age?"),
                                                _mcq("max-age=60 lasts?")]}),
                  FakeReply(json={"answers": {"q1": "seconds", "q2": "a date", "q3": "seconds"}}),
                  _student("Thanks, bye!", done=True)]
        with fake_llm.script(script):
            out = await E.run_dialogue(st, PERSONA, TUTOR_SCENARIO)
    assert out["error"] is None and out["end"] == "done" and out["learner_turns"] == 1
    assert sent[0] == {"action": "start"}
    assert sent[1] == {"resume": {"choice": "skip"}}
    assert sent[2] == {"text": "Quiz me on this please."}
    assert sent[3] == {"resume": {"answers": {"q1": "seconds", "q2": "a date", "q3": "seconds"}}}
    assert len(sent) == 4  # `done` is not sent to the tutor
    quiz_req = next(r for r in fake_llm.requests
                    if r["output_config"]["format"]["schema"].get("title") == "StudentQuizAnswers")
    answers = quiz_req["output_config"]["format"]["schema"]["properties"]["answers"]
    assert set(answers["required"]) == {"q1", "q2", "q3"} and answers["additionalProperties"] is False
    kinds = [(e["role"], e.get("kind")) for e in out["transcript"]]
    assert ("card", "session_start") in kinds and ("card", "quiz") in kinds and ("card", "quiz_result") in kinds
    assert ("learner", "quiz_answers") in kinds
    assert [t["input"] for t in out["turns"]] == ["start", "resume:session_start", "text", "resume:quiz"]
    assert out["cost_usd"]["student"] >= 0 and out["cost_usd"]["tutor"] >= 0


async def test_student_sees_only_persona_goal_and_visible_transcript(engine, restore_consent):
    E.set_consent(engine, personal=False, raw=False)
    async with tutor_stack(engine) as st:
        script = [_student("What is an ETag?"), FakeReply(json={"route": "question"}),
                  FakeReply(text="An ETag names a version of a response. What do you think it is for?"),
                  _student("bye", done=True)]
        with fake_llm.script(script):
            out = await E.run_dialogue(st, PERSONA, QA_SCENARIO)
    assert out["end"] == "done"
    students = [r for r in fake_llm.requests
                if (r.get("output_config") or {}).get("format", {}).get("schema", {}).get("title") == "StudentTurn"]
    assert len(students) == 2
    prompt = students[1]["messages"][0]["content"]
    assert PERSONA["description"] in prompt and QA_SCENARIO["goal"] in prompt
    assert "An ETag names a version of a response." in prompt
    for internal in ("<context>", "kb__search", "trace", "cost_usd", "Roadmap: eval-http-caching"):
        assert internal not in prompt


async def test_max_turns_ends_the_dialogue(engine, restore_consent):
    E.set_consent(engine, personal=False, raw=False)
    async with tutor_stack(engine) as st:
        script = [_student("q1"), FakeReply(json={"route": "question"}), FakeReply(text="a1"),
                  _student("q2"), FakeReply(json={"route": "question"}), FakeReply(text="a2")]
        with fake_llm.script(script):
            out = await E.run_dialogue(st, PERSONA, QA_SCENARIO)
    assert out["end"] == "max_turns" and out["learner_turns"] == 2 and out["error"] is None


async def test_a_tutor_error_event_ends_the_dialogue_as_error(engine, restore_consent, monkeypatch):
    E.set_consent(engine, personal=False, raw=False)
    real = E.run_turn

    async def failing(stack, sid, turn):
        r = await real(stack, sid, turn)
        if "text" in turn:
            r.error = "The tutor is unavailable right now."
        return r

    monkeypatch.setattr(E, "run_turn", failing)
    async with tutor_stack(engine) as st:
        with fake_llm.script([_student("hi"), FakeReply(json={"route": "question"}), FakeReply(text="hello")]):
            out = await E.run_dialogue(st, PERSONA, QA_SCENARIO)
    assert out["end"] == "error" and out["error_kind"] == "tutor"
    assert "unavailable" in out["error"] and out["learner_turns"] == 1


async def test_a_student_failure_is_a_student_error(engine, restore_consent, monkeypatch):
    E.set_consent(engine, personal=False, raw=False)

    def down(*a, **k):
        raise LLMUnavailable("Haiku unavailable: boom")

    monkeypatch.setattr(E, "haiku_json", down)
    async with tutor_stack(engine) as st:
        out = await E.run_dialogue(st, PERSONA, QA_SCENARIO)
    assert out["end"] == "error" and out["error_kind"] == "student" and "boom" in out["error"]


def test_identical_requests_in_one_dialogue_replay_in_order(tmp_path, monkeypatch):
    """Two quizzes on one skill send the same `Quiz` request and get two answers live; replay must serve them in
    the recorded order, not the last one twice."""
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    schema = {"title": "Same", "type": "object", "properties": {"v": {"type": "string"}}, "required": ["v"],
              "additionalProperties": False}

    def call() -> str:
        return llm.haiku_json(system="s", prompt="the same prompt", schema=schema)["v"]

    with E.llm_mode("record", tmp_path), E.distinct_repeats(), \
            fake_llm.script([FakeReply(json={"v": "first"}), FakeReply(json={"v": "second"})]):
        assert [call(), call()] == ["first", "second"]
    assert len(list(tmp_path.glob("*.json"))) == 2
    with E.llm_mode("replay", tmp_path), E.distinct_repeats():
        assert [call(), call()] == ["first", "second"]
    with E.llm_mode("replay", tmp_path), E.distinct_repeats():  # the count restarts with each block
        assert call() == "first"


def test_ingest_jobs_are_requeued_in_spec_order(engine):
    """Whatever order approve enqueued the resources in (Postgres may return them by heap or by index), the
    stack's ingestion runs them in spec order, so document ids and index ties are the same every run."""
    from sqlalchemy import select

    from backend.tutor.ingest import service
    from backend.tutor.models import Job, Resource, Roadmap
    from backend.tutor.repo import create_roadmap
    from backend.tutor.roadmap.spec import RoadmapSpec
    from backend.tutor.eval import tutor_stack as TS

    spec = RoadmapSpec.model_validate(json.loads((TS.TUTOR_NET / "roadmap.json").read_text(encoding="utf-8")))
    spec_keys = [r.id for st in spec.stages for r in st.resources]
    with session_scope(engine) as s:
        rm = create_roadmap(s, slug="tutor-eval-order-test", title=spec.title, source_text="t")
        rm.status = "parsed"
        s.flush()
        service.approve(s, rm, spec, {}, agent=False)
        for j in s.scalars(select(Job).where(Job.roadmap_id == rm.id)).all():  # enqueue in reverse spec order
            s.delete(j)
        s.flush()
        by_key = {r.key: r for r in s.scalars(select(Resource).where(Resource.roadmap_id == rm.id))}
        for k in reversed(spec_keys):
            service.enqueue_ingest(s, by_key[k])
        TS.requeue_in_spec_order(s, rm.id, spec)
        jobs = s.scalars(select(Job).where(Job.roadmap_id == rm.id).order_by(Job.id)).all()
        keys = {str(r.id): r.key for r in by_key.values()}
        order = [keys[j.payload["resource_id"]] for j in jobs]
        s.delete(s.get(Roadmap, rm.id))
    assert order == spec_keys


# --- the judge --------------------------------------------------------------------------------------------

def test_judge_returns_the_rubric_verdict_and_caches_it(tmp_path):
    with fake_llm.script([FakeReply(json=VERDICT)]):
        verdict = J.judge(TRANSCRIPT, cache_dir=tmp_path)
    assert verdict == {**{c: VERDICT[c] for c in J.CRITERIA}, "rationale": VERDICT["rationale"]}
    assert [p.name for p in tmp_path.iterdir()] == [f"{J.cache_key(TRANSCRIPT)}.json"]
    req = fake_llm.requests[0]
    assert set(req["output_config"]["format"]["schema"]["required"]) == {*J.CRITERIA, "rationale"}
    sent = req["messages"][0]["content"]
    assert "What would max-age=60 mean?" in sent and "Freshness lifetimes" in sent
    assert all(c in str(req["system"]) for c in J.CRITERIA)  # the rubric (a string, or a cached block)


QUIZ_TRANSCRIPT = [*TRANSCRIPT,
                   {"role": "card", "kind": "quiz", "text": "Quiz on cache-control:\nq1 (mcq): Unit of max-age?"},
                   {"role": "learner", "kind": "quiz_answers", "text": "q1: a date"},
                   {"role": "card", "kind": "quiz_result",
                    "text": "Quiz result:\nq1: score 0. The answer is: seconds."},
                   {"role": "card", "kind": "plan", "text": "Today's plan: Cache-Control"}]


def test_render_attributes_quiz_grading_to_the_tutor_for_the_judge():
    """Quiz grading that gives the right answer is the tutor correcting the learner: the judge must see it as the
    tutor's turn, not an anonymous card. The student's view is unchanged (its recordings stay valid)."""
    judged = J.render(QUIZ_TRANSCRIPT, tutor_cards=True)
    assert "Tutor (quiz grading): Quiz result:\nq1: score 0. The answer is: seconds." in judged
    assert "Tutor (quiz): Quiz on cache-control:" in judged
    assert "[plan] Today's plan: Cache-Control" in judged  # other cards stay cards
    student = J.render(QUIZ_TRANSCRIPT, learner="You")
    assert "[quiz_result] Quiz result:" in student and "Tutor (quiz" not in student
    with fake_llm.script([FakeReply(json=VERDICT)]):
        J.judge(QUIZ_TRANSCRIPT, cache_dir=Path(tempfile.mkdtemp()))
    sent = fake_llm.requests[0]
    assert "Tutor (quiz grading): Quiz result:" in sent["messages"][0]["content"]
    assert "quiz grading" in str(sent["system"])  # the rubric says grading feedback counts as a correction
    assert J.RUBRIC_VERSION == "2"


def test_judge_cache_hit_costs_nothing(tmp_path, monkeypatch):
    with fake_llm.script([FakeReply(json=VERDICT)]):
        first = J.judge(TRANSCRIPT, cache_dir=tmp_path)

    def no_client():
        raise AssertionError("a cached verdict must not create a client")

    monkeypatch.setattr(llm, "haiku_client", no_client)
    trace = start_trace("judge-cache-test")
    assert J.judge(TRANSCRIPT, cache_dir=tmp_path) == first
    assert trace.summary()["cost_usd"] == 0 and trace.llm_calls == 0
    changed = [*TRANSCRIPT, {"role": "learner", "text": "one more"}]
    with pytest.raises(AssertionError):  # another transcript is another key
        J.judge(changed, cache_dir=tmp_path)


def test_judge_key_depends_on_the_rubric_version(monkeypatch):
    before = J.cache_key(TRANSCRIPT)
    monkeypatch.setattr(J, "RUBRIC_VERSION", J.RUBRIC_VERSION + "-next")
    assert J.cache_key(TRANSCRIPT) != before


def test_judge_failure_is_error_not_pass(tmp_path, monkeypatch):
    def down(*a, **k):
        raise LLMUnavailable("Haiku declined the request")

    monkeypatch.setattr(J, "haiku_json", down)
    verdict = J.judge(TRANSCRIPT, cache_dir=tmp_path)
    assert set(verdict) == {"error"} and "declined" in verdict["error"]
    assert not list(tmp_path.iterdir())  # an error is never cached

    dialogues = {"a": {"error": None, "error_kind": None, "verdict": verdict, "turns": []},
                 "b": {"error": None, "error_kind": None, "verdict": {**{c: True for c in J.CRITERIA},
                                                                      "rationale": "ok"}, "turns": []}}
    summary = E.summarise(dialogues)
    assert summary["judge_errors"] == 1
    for c in J.CRITERIA:
        assert summary["metrics"][c] == {"passed": 1, "total": 1, "rate": 1.0}
    assert summary["metrics"]["dialogue_completion"] == {"passed": 2, "total": 2, "rate": 1.0}


def test_summary_counts_student_errors_and_completion():
    ok = {"error": None, "error_kind": None, "verdict": {**{c: False for c in J.CRITERIA}, "rationale": "r"},
          "turns": []}
    dialogues = {"a": ok, "b": {"error": "x", "error_kind": "student", "verdict": None, "turns": []},
                 "c": {"error": "y", "error_kind": "tutor", "verdict": None, "turns": []}}
    s = E.summarise(dialogues)
    assert s["student_errors"] == 1 and s["judge_errors"] == 0
    assert s["metrics"]["dialogue_completion"] == {"passed": 1, "total": 3, "rate": pytest.approx(1 / 3)}
    assert all(s["metrics"][c] == {"passed": 0, "total": 1, "rate": 0.0} for c in J.CRITERIA)
    assert E.strict_problems(s)  # a student error is a run problem
    assert any("no judged dialogue" in p for p in E.strict_problems(E.summarise({"c": dialogues["c"]})))


# --- trajectory -------------------------------------------------------------------------------------------

def _events() -> list[dict]:
    spans = [
        {"name": "node:coordinator", "kind": "node", "status": "ok"},
        {"name": "classify", "kind": "llm", "status": "ok", "model": "claude-haiku-5-5", "input_tokens": 100,
         "output_tokens": 10},
        {"name": "tool:kb.search", "kind": "tool", "tool": "kb.search", "ok": True, "status": "ok"},
        {"name": "tool:web.search", "kind": "tool", "tool": "web.search", "ok": True, "status": "ok"},
        {"name": "teacher", "kind": "llm", "status": "ok", "model": "claude-haiku-5-5", "input_tokens": 1000,
         "output_tokens": 200, "cache_read_tokens": 500, "cache_write_tokens": 0},
    ]
    trace = {"input_tokens": 1100, "output_tokens": 210, "cache_read_tokens": 500, "cache_write_tokens": 0,
             "cost_usd": 0.0002, "spans": spans}
    return [{"type": "node", "name": "coordinator"}, {"type": "node", "name": "compact"},
            {"type": "node", "name": "teacher"}, {"type": "reply", "text": "hi", "sources": {}, "notice": None},
            {"type": "done", "trace": trace}]


def test_trajectory_metrics_from_trace():
    turn = E.turn_summary("text", turn_result(_events()))
    assert turn == {"input": "text", "nodes": ["coordinator", "compact", "teacher"], "n_nodes": 3,
                    "tools": ["kb.search", "web.search"], "n_tool_calls": 2, "tokens": 1810, "cost_usd": 0.0002,
                    "error": None}
    start = E.turn_summary("start", turn_result([{"type": "node", "name": "coordinator"},
                                                 {"type": "node", "name": "planner"},
                                                 {"type": "done", "trace": {"cost_usd": 0.0, "spans": []}}]))
    assert (start["n_nodes"], start["n_tool_calls"], start["tokens"], start["cost_usd"]) == (2, 0, 0, 0.0)
    t = E.trajectory({"a": {"turns": [turn, start]}, "b": {"turns": [turn]}})
    assert t["turns"] == 3
    assert t["nodes_per_turn"] == pytest.approx(8 / 3)
    assert t["tool_calls_per_turn"] == pytest.approx(4 / 3)
    assert t["tokens_per_turn"] == pytest.approx(3620 / 3)
    assert t["cost_per_turn_usd"] == pytest.approx(0.0004 / 3)
    assert E.trajectory({})["turns"] == 0 and E.trajectory({})["nodes_per_turn"] is None


# --- the CLI ------------------------------------------------------------------------------------------------

def test_cli_records_then_replays_strict(monkeypatch, tmp_path, db_url, capsys, engine, restore_consent):
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    monkeypatch.setattr(llm, "_foundry_async_client", lambda: FakeAsyncAnthropic())
    rec, out, cache = tmp_path / "rec", tmp_path / "out", tmp_path / "judge"
    base = ["--split", "dev", "--repeats", "1", "--recordings-dir", str(rec), "--out-dir", str(out),
            "--judge-cache-dir", str(cache), "--database-url", db_url]

    assert E.main([*base, "--record"]) == 0
    dirs = sorted(p.name for p in rec.iterdir())
    assert dirs == ["advanced__etags__r1", "beginner__etags__r1", "confused__etags__r1"]
    assert list(cache.glob("*.json"))
    transcripts = sorted((out / "tutor_transcripts").glob("*.json"))
    assert [p.stem for p in transcripts] == dirs
    doc = json.loads(transcripts[0].read_text(encoding="utf-8"))
    assert set(doc) == {"config", "persona", "scenario", "split", "transcript", "verdict"}
    assert doc["config"] == "advanced/etags/r1" and doc["split"] == "dev" and doc["transcript"]

    assert E.main([*base, "--strict"]) == 0
    latest = out / "tutor_dev_latest.md"
    assert latest.is_file() and "split: dev" in latest.read_text(encoding="utf-8")
    result = json.loads(sorted(out.glob("tutor_dev_2*.json"))[-1].read_text(encoding="utf-8"))
    assert result["errors"] == 0 and result["judge_errors"] == 0 and len(result["dialogues"]) == 3
    assert result["cost_by_component"]["judge"] == 0  # every verdict came from the cache

    # a rubric bump: --rejudge replays the dialogues and calls only the judge, for the verdicts not cached yet
    before = len(list(cache.glob("*.json")))  # one per distinct transcript
    monkeypatch.setattr(J, "RUBRIC_VERSION", "test-bump")
    fake_llm.reset()
    assert E.main([*base, "--rejudge"]) == 0
    assert len(list(cache.glob("*.json"))) == 2 * before
    titles = [r["output_config"]["format"]["schema"].get("title") for r in fake_llm.requests]
    assert titles and set(titles) == {"TutorJudgeVerdict"}  # no tutor or student call was made live
    assert E.main([*base, "--strict"]) == 0

    shutil.rmtree(rec / "beginner__etags__r1")
    assert E.main([*base, "--strict"]) == 1
    assert "STRICT" in capsys.readouterr().out

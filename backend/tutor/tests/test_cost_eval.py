"""The cost eval: prompt cache + answer cache on vs off over one fixed script (fake provider, scripted usage)."""
from __future__ import annotations

import json

import pytest

from backend.core import config, fake_llm, llm
from backend.core.fake_llm import FakeAnthropic, FakeAsyncAnthropic, FakeReply
from backend.tutor.eval import cost_eval as C
from backend.tutor.eval.tutor_stack import new_session, run_turn, set_consent, tutor_stack, turn_result

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _result(*, cost=0.0, usage=(0, 0, 0, 0), error=None, hit=None, reply="ok") -> object:
    """A TurnResult as `run_turn` builds it: `usage` is (input, output, cache_read, cache_write)."""
    spans = []
    if hit is not None:
        spans.append({"name": "cache_lookup", "kind": "cache", "hit": hit})
    i, o, r, w = usage
    trace = {"cost_usd": cost, "input_tokens": i, "output_tokens": o, "cache_read_tokens": r,
             "cache_write_tokens": w, "spans": spans}
    events = [{"type": "reply", "text": reply}] if error is None else [{"type": "error", "message": error}]
    return turn_result([*events, {"type": "done", "trace": trace}])


def test_cost_per_completed_turn():
    """Error turns leave the denominator; a cache hit is a completed turn costing $0."""
    turns = [C.turn_record("a", _result(cost=0.010, usage=(100, 20, 0, 0)), True),
             C.turn_record("b", _result(cost=0.0, hit=True), True),
             C.turn_record("c", _result(cost=0.004, error="boom"), True),
             C.turn_record("setup", _result(cost=0.5), False)]  # not counted
    m = C.metrics(turns)
    assert (m["turns"], m["completed"], m["answer_cache_hits"]) == (3, 2, 1)
    assert m["cost_usd"] == pytest.approx(0.014)
    assert m["cost_per_completed_turn_usd"] == pytest.approx(0.007)  # 0.014 / 2
    assert C.metrics([])["cost_per_completed_turn_usd"] is None


def test_hit_rate_from_trace():
    turns = [C.turn_record("a", _result(usage=(100, 5, 0, 800)), True),
             C.turn_record("b", _result(usage=(100, 5, 700, 100)), True)]
    m = C.metrics(turns)
    assert m["prompt_cache_hit_rate"] == pytest.approx(700 / 1800)  # read / (read + write + input)
    assert C.metrics([C.turn_record("x", _result(usage=(0, 0, 0, 0)), True)])["prompt_cache_hit_rate"] is None


def test_delta_report():
    on = {"turns": 10, "completed": 10, "answer_cache_hits": 2, "cost_usd": 0.06, "cost_per_completed_turn_usd": 0.006,
          "prompt_cache_hit_rate": 0.5, "input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 400,
          "cache_write_tokens": 100}
    off = {**on, "answer_cache_hits": 0, "cost_usd": 0.10, "cost_per_completed_turn_usd": 0.010,
           "prompt_cache_hit_rate": 0.0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    d = C.deltas(on, off)
    assert d["cost_per_completed_turn_usd"] == pytest.approx(-40.0)
    assert d["prompt_cache_hit_rate"] is None  # off is 0: no percentage
    md = C.format_markdown({"split": "test", "provider": "replay", "cost_usd": 0.16, "harness_errors": 0, "n": 18,
                            "modes": {"on": on, "off": off}, "deltas": d, "configs": {}})
    assert "| cost_per_completed_turn_usd | 0.01000 | 0.00600 | -40.0% |" in md
    assert "| prompt_cache_hit_rate | 0.0% | 50.0% | n/a |" in md
    assert "split: test" in md


def test_prompt_cache_restores():
    before = config.PROMPT_CACHE
    with C.prompt_cache(not before):
        assert config.PROMPT_CACHE is (not before)
    assert config.PROMPT_CACHE is before


def test_script_shape():
    sessions = C.load_sessions()
    assert [s["mode"] for s in sessions] == ["tutor"] + ["qa"] * 8
    tutor = sessions[0]["turns"]
    assert [t["split"] for t in tutor] == ["test"] * 5 + ["dev"] * 2 and len(tutor) == 7
    assert tutor[0]["turn"] == {"action": "start"} and tutor[1]["turn"] == {"resume": {"choice": "skip"}}
    qa = [s["turns"][0] for s in sessions[1:]]
    assert all(t["split"] == "test" for t in qa)
    from backend.tutor.tutor.answer_cache import normalize
    norms = [normalize(t["turn"]["text"]) for t in qa]
    assert len(set(norms)) == 5 and len(norms) == 8  # three exact repeats


async def test_usage_reaches_the_turn_record(engine, monkeypatch):
    monkeypatch.setattr(config, "PRICE_TABLE_JSON", '{"fake": {"input": 1.0, "cache_read": 0.1}}')
    set_consent(engine, personal=False, raw=False)
    usage = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 50}
    replies = [FakeReply(json={"route": "question"}, usage=usage),
               FakeReply(tool_uses=[("kb__search", {"roadmap": "eval-http-caching", "query": "max-age"})], usage=usage),
               FakeReply(text="max-age sets how long a response stays fresh.", usage=usage)]
    async with tutor_stack(engine) as st:
        sid = await new_session(st, "qa")
        with fake_llm.script(replies):
            r = await run_turn(st, sid, {"text": "What does max-age do?"})
    rec = C.turn_record("t", r, True)
    assert rec["completed"] and rec["input_tokens"] >= 100 and rec["cache_read_tokens"] >= 300
    assert rec["cache_write_tokens"] >= 50 and rec["cost_usd"] > 0 and not rec["answer_cache_hit"]


def test_cli_records_then_replays_strict(monkeypatch, tmp_path, db_url, capsys, engine):
    """`on` serves the repeat from the answer cache, `off` asks the model again; each mode has its own recordings."""
    monkeypatch.setattr(llm, "_foundry_client", lambda: FakeAnthropic())
    monkeypatch.setattr(llm, "_foundry_async_client", lambda: FakeAsyncAnthropic())
    monkeypatch.setattr(config, "PRICE_TABLE_JSON", '{"fake": {"input": 1.0, "output": 2.0, "cache_read": 0.1}}')
    qa = lambda i, text: {"id": f"qa-{i}", "mode": "qa", "turns": [{"turn": {"text": text}, "split": "test"}]}  # noqa: E731
    monkeypatch.setattr(C, "load_sessions", lambda: [qa(1, "What does max-age do?"), qa(2, "Why do caches exist?"),
                                                     qa(3, "WHAT DOES MAX-AGE DO")])
    rec, out = tmp_path / "rec", tmp_path / "out"
    base = ["--split", "test", "--recordings-dir", str(rec), "--out-dir", str(out), "--database-url", db_url]
    usage = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 0}

    def reply(kwargs):  # by request, so the two modes need not consume the same number of calls
        if fake_llm._schema_format(kwargs) is not None:
            return FakeReply(json={"route": "question"}, usage=usage)
        last = kwargs["messages"][-1]["content"]
        if isinstance(last, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in last):
            return FakeReply(text="max-age sets how long a response stays fresh [1].", citations=[0], usage=usage)
        return FakeReply(tool_uses=[("kb__search", {"roadmap": "eval-http-caching", "query": "max-age"})], usage=usage)

    monkeypatch.setattr(fake_llm, "_next_reply", reply)
    assert C.main([*base, "--record"]) == 0
    assert (rec / "on").is_dir() and (rec / "off").is_dir()
    assert C.main([*base, "--strict"]) == 0
    results = sorted(out.glob("cost_test_2*.json"))
    assert len(results) == 2 and (out / "cost_test_latest.md").is_file()
    got = json.loads(results[-1].read_text(encoding="utf-8"))
    assert got["split"] == "test" and got["harness_errors"] == 0
    assert got["modes"]["off"]["answer_cache_hits"] == 0 and got["modes"]["on"]["answer_cache_hits"] == 1
    assert got["modes"]["on"]["turns"] == got["modes"]["off"]["turns"] == 3
    assert got["modes"]["on"]["cost_usd"] < got["modes"]["off"]["cost_usd"]  # the hit cost nothing


# --- script fidelity: what did not run, what was auto-answered -------------------------------------------------

def test_card_answer_per_kind():
    assert C.card_answer({"kind": "session_start", "options": ["skip"]}) == {"choice": "skip"}
    assert C.card_answer({"kind": "approval", "id": "a1"}) == {"approved": False, "card": "a1"}
    assert C.card_answer({"kind": "quiz", "questions": [{"id": "q1"}, {"id": "q2"}]}) == {
        "answers": {"q1": "I am not sure.", "q2": "I am not sure."}}
    with pytest.raises(RuntimeError):
        C.card_answer({"kind": "plan"})


async def test_skip_without_pending_card_is_recorded_not_run(engine):
    set_consent(engine, personal=False, raw=False)
    session = {"id": "t", "mode": "tutor", "turns": [
        {"turn": {"action": "start"}, "split": "test"}, {"turn": {"resume": {"choice": "skip"}}, "split": "test"}]}
    async with tutor_stack(engine) as st:
        async def quiet(stack, sid, turn):
            return turn_result([{"type": "reply", "text": "hi"}, {"type": "done", "trace": {}}])
        orig, C.run_turn = C.run_turn, quiet
        try:
            out = await C.run_session(st, session, "all")
        finally:
            C.run_turn = orig
    assert [t["input"] for t in out["turns"]] == ["action"]
    assert out["not_run"] == [{"input": "skip", "counted": True, "reason": "no card was pending"}]
    assert out["auto_answers"] == []


async def test_declined_approval_is_recorded_and_counted(engine):
    set_consent(engine, personal=False, raw=False)
    session = {"id": "t", "mode": "tutor", "turns": [{"turn": {"text": "hello"}, "split": "test"}]}
    card = {"kind": "approval", "id": "a1", "summary": "s"}
    calls = []

    async def scripted(stack, sid, turn):
        calls.append(turn)
        if len(calls) == 1:
            return turn_result([{"type": "interrupt", "value": card}, {"type": "done", "trace": {}}])
        return turn_result([{"type": "reply", "text": "ok"}, {"type": "done", "trace": {}}])

    async with tutor_stack(engine) as st:
        orig, C.run_turn = C.run_turn, scripted
        try:
            out = await C.run_session(st, session, "all")
        finally:
            C.run_turn = orig
    assert calls[1] == {"resume": {"approved": False, "card": "a1"}}
    assert len(out["turns"]) == 2 and all(t["counted"] for t in out["turns"])
    assert out["auto_answers"] == [{"after": "hello", "kind": "approval",
                                    "answer": {"approved": False}, "counted": True}]
    md = C.format_markdown({"split": "test", "provider": "replay", "cost_usd": 0.0, "harness_errors": 0, "n": 1,
                            "modes": {"on": C.metrics(out["turns"]), "off": C.metrics(out["turns"])},
                            "deltas": {}, "configs": {"on/t": out}})
    assert "Script notes" in md and "the approval card after `hello` was auto-answered" in md

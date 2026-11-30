"""Tutor eval: simulated students hold multi-turn sessions with the real tutor; a rubric judge grades each transcript
and each turn's trace gives the trajectory numbers.

`data/tutor_personas.json` holds three personas (beginner, confused, advanced) and two scenarios over the
HTTP-caching fixture roadmap: a tutor-mode lesson on `cache-control` (split `test`) and a free Q&A session about
ETags (split `dev`), each at most `max_turns` (6) learner messages. Every persona plays every scenario `--repeats`
times (default 2); each repeat is its own config, `<persona>/<scenario>/r<n>`, so the cost guard can stop a live run
between dialogues. Personal-fact consent is off: no learner facts reach the tutor (memory has its own suite).

A dialogue, with fixed rules:
- a fresh tutor stack (`tutor_stack`), the scenario's `setup.mastery` written, a new session in the scenario's mode;
- the first turn is `{"action": "start"}`;
- every card is answered before the student speaks again: a session-start card with `skip`, a quiz card by the
  student model (one string per question, through a per-question schema), an approval card declined;
- then the student model (`simulate_student`) writes the next message from its persona, the goal and the visible
  transcript only (never the tutor's context, tools or traces), until it says `done` or has sent `max_turns`;
- an `error` event from the tutor ends the dialogue as a tutor error; a failed student call (an outage, a refusal,
  in replay a missing recording) as a student error; anything else raised as a harness error.

A dialogue that ended without an error is judged (`judge.judge`, cached in `cache/judge/`). The metrics: each rubric
criterion's pass rate over the judged dialogues, `dialogue_completion` (dialogues that ended without an error),
the per-turn trajectory means over every tutor turn (`nodes_per_turn`, `tool_calls_per_turn`, `tokens_per_turn`:
input + output + cache read + cache write, `cost_per_turn_usd`), and `judge_errors` and `student_errors`, which are
reported and never scored as a pass or a fail.

Each transcript is written, redacted, to `results/tutor_transcripts/<config, "/" -> "__">.json` as
`{config, persona, scenario, split, transcript, verdict}`.

Modes: replay (default, free: `LLM_PROVIDER=replay` over `eval/recordings/tutor/<config>/`, one directory per
dialogue because repeats send identical first requests; within a dialogue a repeated identical request, such as a
second quiz on the same skill, gets its own file, see `distinct_repeats`) and `--record` (live Haiku, writes
redacted recordings,
clearing each config's directory first; aborts with exit code 2 when the projected cost of tutor, student and judge
together passes `--max-projected-usd`, default 0.60). `--rejudge` replays the dialogues and calls only the judge
live, for verdicts the cache lacks (after a RUBRIC_VERSION bump).

    python -m backend.tutor.eval.tutor_eval --record --split all      # live, costs money
    python -m backend.tutor.eval.tutor_eval --strict --split all      # replay; exit 1 on any run problem (CI)
    python -m backend.tutor.eval.tutor_eval                           # replay of the test split

Run it with DATABASE_URL pointing at a Postgres server: a scratch database is created and dropped."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import threading
from collections import Counter
from pathlib import Path

from backend.core import llm_replay
from backend.core.llm import LLMUnavailable, haiku_json
from backend.core.llm_replay import ReplayMiss
from backend.core.redact import redact_obj
from backend.core.trace import start_trace
from backend.tutor.eval import judge as judge_mod
from backend.tutor.eval.common import (
    CostGuardAbort,
    llm_mode,
    run_configs,
    scratch_engine,
    split_filter,
    write_results,
)
from backend.tutor.eval.judge import CRITERIA, render
from backend.tutor.eval.tutor_stack import TurnResult, new_session, run_turn, set_consent, tutor_stack
from backend.tutor.learner.store import set_mastery
from backend.tutor.tutor.assessor import MAX_ANSWER_CHARS

HERE = Path(__file__).parent
DATA_FILE = HERE / "data" / "tutor_personas.json"
RECORDINGS_DIR = HERE / "recordings" / "tutor"
RESULTS_DIR = HERE / "results"
JUDGE_CACHE_DIR = HERE / "cache" / "judge"
TRANSCRIPTS = "tutor_transcripts"  # under the results directory
MAX_PROJECTED_USD = 0.60
REPEATS = 2
NAME = "tutor"
MAX_CARDS_PER_TURN = 4  # cards answered in a row before the dialogue is called stuck
MODE_TEXT = {"tutor": "a guided tutor-mode lesson that follows the study plan",
             "qa": "a free question-and-answer session"}

STUDENT_SYSTEM = """You role-play a learner who is chatting with an AI tutor in a study app, so that the tutor can be
evaluated. Stay in character as the persona you are given and pursue the session goal. Write only the learner's
next chat message: plain text, one to three sentences, no role label. React to what the tutor said last; when it
asked you something, answer in character (a learner with misconceptions answers with them). Never say that you
are simulated or that this is an evaluation. Set done to true when the goal is reached or the session has nothing
more to give you (then the message is a short goodbye); otherwise false."""

QUIZ_SYSTEM = """You role-play a learner who is chatting with an AI tutor in a study app, so that the tutor can be
evaluated. The tutor has given you a quiz. Answer every question as your persona would, in character (a learner
with misconceptions answers with them; a beginner may get some wrong). For a multiple-choice question, answer with
the exact text of the option you pick; for a short-answer question, write one or two sentences."""

STUDENT_SCHEMA = {
    "title": "StudentTurn",
    "type": "object",
    "properties": {"message": {"type": "string"}, "done": {"type": "boolean"}},
    "required": ["message", "done"],
    "additionalProperties": False,
}


@contextlib.contextmanager
def distinct_repeats():
    """Inside the block, the n-th identical model request (n > 1) is recorded and replayed as `<key>-<n>.json`.
    A dialogue can send one request twice and get two answers live (two quizzes on the same skill send the same
    `Quiz` prompt); keyed on the request alone, the second recording would overwrite the first and replay would
    serve it twice. Record and replay make the same calls in the same order, so the counts agree. Only
    `llm_replay._path` is rebound, for the block."""
    real, seen, lock = llm_replay._path, Counter(), threading.Lock()

    def path(kwargs: dict) -> Path:
        first = real(kwargs)
        with lock:
            seen[first.name] += 1
            n = seen[first.name]
        return first if n == 1 else first.with_name(f"{first.stem}-{n}.json")

    llm_replay._path = path
    try:
        yield
    finally:
        llm_replay._path = real


class DialogueError(RuntimeError):
    """The dialogue cannot go on under its rules (an unknown card, a card with no allowed answer, a stuck turn)."""


class StudentError(RuntimeError):
    """The student model's call failed."""


# -- data and configs --------------------------------------------------------------------------------------
def load_data() -> dict:
    return json.loads(DATA_FILE.read_text(encoding="utf-8"))


def configs(personas: list[dict], scenarios: list[dict], *, repeats: int) -> list[str]:
    return [f"{p['id']}/{s['id']}/r{n}" for s in scenarios for p in personas for n in range(1, repeats + 1)]


def config_slug(config: str) -> str:
    return config.replace("/", "__")


# -- what the learner sees ---------------------------------------------------------------------------------
def _plan_text(today: dict | None) -> str:
    skills = (today or {}).get("skills") or []
    if not skills:
        return "Today's plan: nothing left to study."
    return "Today's plan: " + "; ".join(
        sk["title"] + (" (objectives: " + "; ".join(sk.get("objectives") or []) + ")" if sk.get("objectives") else "")
        for sk in skills)


def _quiz_text(card: dict) -> str:
    lines = [f"Quiz on {card.get('skill_id')}:"]
    for q in card.get("questions", []):
        line = f"{q['id']} ({q['type']}): {q['prompt']}"
        if q.get("options"):
            line += " Options: " + " | ".join(q["options"])
        lines.append(line)
    return "\n".join(lines)


def _quiz_result_text(event: dict) -> str:
    lines = ["Quiz result:"]
    lines += [f"{g['id']}: score {g['score']:g}. {g.get('feedback') or ''}".rstrip() for g in event.get("grades", [])]
    m = event.get("mastery") or {}
    if m:
        lines.append(f"Mastery of {event.get('skill_id')}: {m.get('before', 0):.2f} -> {m.get('after', 0):.2f}")
    return "\n".join(lines)


def card_entry(card: dict) -> dict:
    """A card as the learner sees it (no ids, no dates)."""
    kind = card.get("kind")
    if kind == "session_start":
        last = (card.get("last") or {}).get("title") or "untitled"
        text = f"Welcome back. Your last session: {last}. Options: {', '.join(card.get('options', []))}."
    elif kind == "quiz":
        text = _quiz_text(card)
    elif kind == "approval":
        text = f"Approval requested: {card.get('summary')}"
    else:
        text = f"A {kind} card."
    return {"role": "card", "kind": kind, "text": text}


def _reply_entry(event: dict) -> dict:
    entry: dict = {"role": "tutor", "text": event.get("text") or ""}
    sources = event.get("sources") or {}
    listed = [{"n": s.get("n"), "title": s.get("title"), "url": s.get("url")} for s in sources.get("roadmap") or []]
    listed += [{"title": w.get("title"), "url": w.get("url")} for w in sources.get("web") or []]
    if listed:
        entry["sources"] = listed
    if event.get("notice"):
        entry["notice"] = event["notice"]
    return entry


def visible(events: list[dict]) -> list[dict]:
    """The transcript entries a turn's events add: replies, plans, quiz results and errors (cards are added by the
    caller, with the answer it sent)."""
    out = []
    for e in events:
        kind = e.get("type")
        if kind == "reply":
            out.append(_reply_entry(e))
        elif kind == "plan":
            out.append({"role": "card", "kind": "plan", "text": _plan_text(e.get("today"))})
        elif kind == "quiz_result":
            out.append({"role": "card", "kind": "quiz_result", "text": _quiz_result_text(e)})
        elif kind == "error":
            out.append({"role": "card", "kind": "error", "text": str(e.get("message") or "")})
    return out


# -- the student ---------------------------------------------------------------------------------------------
def _student_prompt(persona: dict, transcript: list[dict], goal: str | None = None) -> str:
    seen = render(transcript, learner="You") if transcript else "(nothing yet: you speak first)"
    parts = [f"Your persona:\n{persona['description']}"]
    if goal:
        parts.append(f"Your goal for this session:\n{goal}")
    parts.append(f"The session so far:\n<transcript>\n{seen}\n</transcript>")
    return "\n\n".join(parts)


def simulate_student(persona: dict, transcript: list[dict], *, goal: str | None = None) -> dict:
    """The student's next message: `{"message": str, "done": bool}`, one Haiku call in the current trace. It sees
    the persona, the goal and the visible transcript only. LLMUnavailable (and ReplayMiss) propagate."""
    out = haiku_json(system=STUDENT_SYSTEM, prompt=_student_prompt(persona, transcript, goal)
                     + "\n\nWrite your next message to the tutor.", schema=STUDENT_SCHEMA, effort="low",
                     max_tokens=1000, span_name="tutor_eval_student")
    return {"message": str(out["message"]).strip(), "done": bool(out["done"])}


def quiz_schema(card: dict) -> dict:
    ids = [q["id"] for q in card.get("questions", [])]
    return {"title": "StudentQuizAnswers", "type": "object",
            "properties": {"answers": {"type": "object", "properties": {i: {"type": "string"} for i in ids},
                                       "required": ids, "additionalProperties": False}},
            "required": ["answers"], "additionalProperties": False}


def answer_quiz(persona: dict, transcript: list[dict], card: dict) -> dict:
    """The quiz resume value, `{"answers": {question id: str}}` for every question, from one Haiku call."""
    out = haiku_json(system=QUIZ_SYSTEM, prompt=_student_prompt(persona, transcript) + "\n\nAnswer the quiz.",
                     schema=quiz_schema(card), effort="low", max_tokens=2000, span_name="tutor_eval_student_quiz")
    got = out.get("answers") or {}
    return {"answers": {q["id"]: str(got.get(q["id"]) or "")[:MAX_ANSWER_CHARS] for q in card["questions"]}}


def card_resume(card: dict) -> dict:
    """The fixed answer to a card that is not a quiz: skip the session-start card, decline an approval."""
    kind = card.get("kind") if isinstance(card, dict) else None
    if kind == "session_start":
        if "skip" not in card.get("options", []):
            raise DialogueError("the session-start card offers no skip")
        return {"choice": "skip"}
    if kind == "approval":
        return {"approved": False, "card": card["id"]}
    raise DialogueError(f"no rule for a {kind!r} card")


# -- trajectory ------------------------------------------------------------------------------------------------
def turn_summary(label: str, r: TurnResult) -> dict:
    """One tutor turn's trajectory numbers, from its node events and its trace."""
    t = r.trace or {}
    tokens = sum(int(t.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                                              "cache_write_tokens"))
    return {"input": label, "nodes": list(r.nodes), "n_nodes": len(r.nodes), "tools": [x["tool"] for x in r.tools],
            "n_tool_calls": len(r.tools), "tokens": tokens, "cost_usd": float(t.get("cost_usd") or 0.0),
            "error": r.error}


def trajectory(dialogues: dict[str, dict]) -> dict:
    """Means per tutor turn over every turn of every dialogue (None when there was no turn)."""
    turns = [t for d in dialogues.values() for t in d.get("turns", [])]
    n = len(turns)

    def mean(key: str) -> float | None:
        return sum(t[key] for t in turns) / n if n else None

    return {"turns": n, "nodes_per_turn": mean("n_nodes"), "tool_calls_per_turn": mean("n_tool_calls"),
            "tokens_per_turn": mean("tokens"), "cost_per_turn_usd": mean("cost_usd")}


# -- a dialogue ------------------------------------------------------------------------------------------------
async def _student(fn, *args, **kwargs) -> tuple[dict, float]:
    trace = start_trace("tutor_eval:student")
    try:
        out = await asyncio.to_thread(fn, *args, **kwargs)
    except (LLMUnavailable, ReplayMiss) as e:
        raise StudentError(f"{type(e).__name__}: {str(e)[:300]}") from e
    return out, float(trace.summary()["cost_usd"])


async def run_dialogue(stack, persona: dict, scenario: dict) -> dict:
    """One dialogue on `stack` under the rules in the module docstring. Returns {transcript, turns (turn_summary),
    error, error_kind (None | "tutor" | "student" | "harness"), end ("done" | "max_turns" | "error"),
    learner_turns, cost_usd: {tutor, student}}."""
    mode = scenario["mode"]
    transcript: list[dict] = [{"role": "card", "kind": "session",
                               "text": f"New session on the roadmap 'HTTP caching': {MODE_TEXT[mode]}."}]
    turns: list[dict] = []
    cost = {"tutor": 0.0, "student": 0.0}
    state = {"learner_turns": 0}

    async def tutor(sid: str, turn: dict, label: str) -> TurnResult:
        r = await run_turn(stack, sid, turn)
        turns.append(turn_summary(label, r))
        cost["tutor"] += turns[-1]["cost_usd"]
        transcript.extend(visible(r.events))
        return r

    async def settle(sid: str, r: TurnResult) -> TurnResult:
        """Answer cards until the turn ends without one."""
        for _ in range(MAX_CARDS_PER_TURN):
            if r.error or r.interrupt is None:
                return r
            card = r.interrupt
            transcript.append(card_entry(card))
            if isinstance(card, dict) and card.get("kind") == "quiz":
                value, spent = await _student(answer_quiz, persona, transcript, card)
                cost["student"] += spent
                answers = "\n".join(f"{k}: {v}" for k, v in value["answers"].items())
                transcript.append({"role": "learner", "kind": "quiz_answers", "text": answers})
            else:
                value = card_resume(card)
                text = value["choice"] if "choice" in value else "declined"
                transcript.append({"role": "learner", "kind": card.get("kind"), "text": text})
            r = await tutor(sid, {"resume": value}, f"resume:{card.get('kind')}")
        if r.interrupt is not None and not r.error:
            raise DialogueError(f"more than {MAX_CARDS_PER_TURN} cards in a row")
        return r

    def result(end: str, error: str | None = None, kind: str | None = None) -> dict:
        return {"transcript": transcript, "turns": turns, "error": error, "error_kind": kind, "end": end,
                "learner_turns": state["learner_turns"],
                "cost_usd": {k: round(v, 6) for k, v in cost.items()}}

    try:
        sid = await new_session(stack, mode)
        r = await settle(sid, await tutor(sid, {"action": "start"}, "start"))
        while not r.error and state["learner_turns"] < scenario["max_turns"]:
            out, spent = await _student(simulate_student, persona, transcript, goal=scenario["goal"])
            cost["student"] += spent
            if out["done"]:
                return result("done")
            transcript.append({"role": "learner", "text": out["message"]})
            state["learner_turns"] += 1
            r = await settle(sid, await tutor(sid, {"text": out["message"]}, "text"))
        if r.error:
            return result("error", r.error, "tutor")
        return result("max_turns")
    except StudentError as e:
        return result("error", str(e), "student")
    except Exception as e:  # noqa: BLE001 - a failed dialogue is reported, the run goes on
        return result("error", f"{type(e).__name__}: {str(e)[:300]}", "harness")


async def run_config(engine, config: str, persona: dict, scenario: dict, *, judge_cache_dir: Path,
                     transcripts_dir: Path, judge_mode=contextlib.nullcontext) -> dict:
    """One dialogue on a fresh stack, judged when it ended without an error (inside `judge_mode()`, e.g. a live
    provider for `--rejudge`); its transcript file is written."""
    set_consent(engine, personal=False, raw=False)
    try:
        async with tutor_stack(engine) as st:
            for skill_id, mastery in (scenario.get("setup") or {}).get("mastery", {}).items():
                await asyncio.to_thread(set_mastery, engine, st.slug, skill_id, mastery, None)
            out = await run_dialogue(st, persona, scenario)
    except Exception as e:  # noqa: BLE001 - the stack itself failed
        out = {"transcript": [], "turns": [], "error": f"{type(e).__name__}: {str(e)[:300]}", "error_kind": "harness",
               "end": "error", "learner_turns": 0, "cost_usd": {"tutor": 0.0, "student": 0.0}}
    verdict, judge_cost = None, 0.0
    if out["error"] is None:
        trace = start_trace("tutor_eval:judge")
        with judge_mode():
            verdict = await asyncio.to_thread(judge_mod.judge, out["transcript"], cache_dir=judge_cache_dir)
        judge_cost = float(trace.summary()["cost_usd"])
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    doc = {"config": config, "persona": persona["id"], "scenario": scenario["id"], "split": scenario["split"],
           "transcript": out["transcript"], "verdict": verdict}
    (transcripts_dir / f"{config_slug(config)}.json").write_text(
        json.dumps(redact_obj(doc), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    costs = {**out["cost_usd"], "judge": round(judge_cost, 6)}
    return {"config": config, "persona": persona["id"], "scenario": scenario["id"], "split": scenario["split"],
            "end": out["end"], "error": out["error"], "error_kind": out["error_kind"],
            "learner_turns": out["learner_turns"], "verdict": verdict, "turns": out["turns"],
            "cost_by_component": costs, "cost_usd": round(sum(costs.values()), 6)}


# -- aggregation -------------------------------------------------------------------------------------------------
def _rate(passed: int, total: int) -> dict:
    return {"passed": passed, "total": total, "rate": passed / total if total else None}


def summarise(dialogues: dict[str, dict]) -> dict:
    """Pass rates per criterion over judged dialogues (a judge error is counted apart), completion, trajectory and
    error counts."""
    judged = [d["verdict"] for d in dialogues.values()
              if d["error"] is None and d.get("verdict") and "error" not in d["verdict"]]
    metrics = {c: _rate(sum(1 for v in judged if v[c]), len(judged)) for c in CRITERIA}
    metrics["dialogue_completion"] = _rate(sum(1 for d in dialogues.values() if d["error"] is None), len(dialogues))
    metrics.update({k: v for k, v in trajectory(dialogues).items() if k != "turns"})
    kinds = [d.get("error_kind") for d in dialogues.values()]
    return {"n": len(dialogues), "turns": trajectory(dialogues)["turns"], "errors": sum(1 for k in kinds if k),
            "tutor_errors": kinds.count("tutor"), "student_errors": kinds.count("student"),
            "harness_errors": kinds.count("harness"),
            "judge_errors": sum(1 for d in dialogues.values()
                                if d["error"] is None and "error" in (d.get("verdict") or {})),
            "metrics": metrics}


def run_eval(engine, personas: list[dict], scenarios: list[dict], *, split: str, provider: str, repeats: int,
             recordings_dir: Path, judge_cache_dir: Path, out_dir: Path, max_projected_usd: float | None) -> dict:
    """`provider` is record, replay or `rejudge`: the dialogues replay and only the judge calls Haiku live (for
    verdicts the cache lacks); its recordings join the dialogue's, and the cost guard watches the judge spend."""
    rejudge = provider == "rejudge"
    by_persona = {p["id"]: p for p in personas}
    by_scenario = {s["id"]: s for s in scenarios}

    def run(config: str) -> dict:
        persona_id, scenario_id, _ = config.split("/")
        rec = Path(recordings_dir) / config_slug(config)
        if provider == "record" and rec.exists():
            shutil.rmtree(rec)  # a dialogue's recordings are one run's, never a mix of two
        with llm_mode("replay" if rejudge else provider, rec), distinct_repeats():
            out = asyncio.run(run_config(
                engine, config, by_persona[persona_id], by_scenario[scenario_id], judge_cache_dir=judge_cache_dir,
                transcripts_dir=Path(out_dir) / TRANSCRIPTS,
                judge_mode=(lambda: llm_mode("record", rec)) if rejudge else contextlib.nullcontext))
        if rejudge:  # only the judge spent money; that is what the guard must see
            out["cost_usd"] = out["cost_by_component"]["judge"]
        return out

    dialogues = run_configs(configs(personas, scenarios, repeats=repeats), run,
                            provider="record" if rejudge else provider, max_projected_usd=max_projected_usd)
    by_component = {k: round(sum(d["cost_by_component"][k] for d in dialogues.values()), 6)
                    for k in ("tutor", "student", "judge")}
    return {"eval": NAME, "split": split, "provider": provider, "repeats": repeats, **summarise(dialogues),
            "cost_usd": round(sum(by_component.values()), 6), "cost_by_component": by_component,
            "dialogues": dialogues}


# -- report ------------------------------------------------------------------------------------------------------
def _pct(m: dict) -> str:
    return "n/a" if m["rate"] is None else f"{m['rate']:.0%} ({m['passed']}/{m['total']})"


def _num(v: float | None, fmt: str) -> str:
    return "n/a" if v is None else format(v, fmt)


def format_markdown(result: dict) -> str:
    m, c = result["metrics"], result["cost_by_component"]
    if result["provider"] == "record":
        cost_line = (f"- recording cost: ${result['cost_usd']:.4f} (tutor ${c['tutor']:.4f}, student "
                     f"${c['student']:.4f}, judge ${c['judge']:.4f})")
    elif result["provider"] == "rejudge":
        cost_line = (f"- mode: rejudge (dialogues replayed; judge spend ${c['judge']:.4f}; recorded tutor cost "
                     f"${c['tutor']:.4f}, student ${c['student']:.4f})")
    else:
        cost_line = (f"- mode: {result['provider']} (no spend; recorded tutor cost ${c['tutor']:.4f}, student "
                     f"${c['student']:.4f})")
    lines = [
        f"# Tutor eval (split: {result['split']})", "",
        f"- dialogues: {result['n']} ({result['repeats']} repeat(s) per persona and scenario), tutor turns: "
        f"{result['turns']}",
        f"- errors: {result['errors']} (tutor {result['tutor_errors']}, student {result['student_errors']}, harness "
        f"{result['harness_errors']}); judge errors: {result['judge_errors']}",
        cost_line, f"- judge rubric version: {judge_mod.RUBRIC_VERSION}",
        "", "| metric | value |", "|---|---|",
    ]
    lines += [f"| {k} | {_pct(m[k])} |" for k in (*CRITERIA, "dialogue_completion")]
    lines += [f"| nodes_per_turn | {_num(m['nodes_per_turn'], '.2f')} |",
              f"| tool_calls_per_turn | {_num(m['tool_calls_per_turn'], '.2f')} |",
              f"| tokens_per_turn | {_num(m['tokens_per_turn'], '.0f')} |",
              f"| cost_per_turn_usd | {_num(m['cost_per_turn_usd'], '.5f')} |",
              f"| judge_errors | {result['judge_errors']} |", f"| student_errors | {result['student_errors']} |"]
    lines += ["", "| dialogue | end | learner turns | " + " | ".join(CRITERIA) + " |",
              "|---|---|---|" + "---|" * len(CRITERIA)]
    for name, d in result["dialogues"].items():
        v = d.get("verdict") or {}
        marks = (["n/a"] * len(CRITERIA) if not v or "error" in v
                 else ["pass" if v[k] else "FAIL" for k in CRITERIA])
        lines.append(f"| {name} | {d['end']} | {d['learner_turns']} | " + " | ".join(marks) + " |")
    for name, d in result["dialogues"].items():
        if d["error"]:
            lines += ["", f"- `{name}` {d['error_kind']} error: {d['error']}"]
        elif d.get("verdict") and "error" in d["verdict"]:
            lines += ["", f"- `{name}` judge error: {d['verdict']['error']}"]
    lines += ["", f"Transcripts: `results/{TRANSCRIPTS}/`."]
    return "\n".join(lines) + "\n"


def strict_problems(result: dict) -> list[str]:
    """What makes a run unusable: a failed student, judge or harness call (in replay: a request with no recording)
    or a criterion no dialogue was judged on. A tutor error event is a measured outcome, not a run problem."""
    problems = []
    if result["harness_errors"]:
        problems.append(f"{result['harness_errors']} dialogue(s) failed in the harness (in replay mode: a request "
                        f"with no recording)")
    if result["student_errors"]:
        problems.append(f"{result['student_errors']} dialogue(s) lost their student model call")
    if result["judge_errors"]:
        problems.append(f"{result['judge_errors']} judge call(s) failed")
    problems += [f"criterion {c} has no judged dialogue" for c in CRITERIA if result["metrics"][c]["total"] == 0]
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--record", action="store_true", help="live Haiku; writes redacted recordings (costs money)")
    p.add_argument("--split", choices=["dev", "test", "all"], default="test")
    p.add_argument("--repeats", type=int, default=REPEATS)
    p.add_argument("--recordings-dir", type=Path, default=RECORDINGS_DIR)
    p.add_argument("--judge-cache-dir", type=Path, default=JUDGE_CACHE_DIR)
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--max-projected-usd", type=float, default=MAX_PROJECTED_USD)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--rejudge", action="store_true",
                   help="replay the dialogues, call the judge live for verdicts not cached (after a rubric bump)")
    p.add_argument("--strict", action="store_true", help="exit 1 on any run problem (CI)")
    args = p.parse_args(argv)
    if args.record and args.rejudge:
        p.error("--record already judges live; --rejudge replays the dialogues")
    if not args.database_url:
        p.error("DATABASE_URL (or --database-url) is required: the eval needs a Postgres server")
    if args.repeats < 1:
        p.error("--repeats must be at least 1")
    data = load_data()
    scenarios = split_filter(data["scenarios"], args.split)
    provider = "record" if args.record else "rejudge" if args.rejudge else "replay"
    try:
        with scratch_engine(args.database_url) as engine:
            result = run_eval(engine, data["personas"], scenarios, split=args.split, provider=provider,
                              repeats=args.repeats, recordings_dir=args.recordings_dir,
                              judge_cache_dir=args.judge_cache_dir, out_dir=args.out_dir,
                              max_projected_usd=args.max_projected_usd)
    except CostGuardAbort as e:
        print(f"ABORTED: {e}")
        return 2
    markdown = format_markdown(result)
    js, md = write_results(NAME, args.split, result, markdown, args.out_dir)
    print(markdown)
    print(f"wrote {js} and {md}")
    problems = strict_problems(result)
    if problems and (args.strict or args.record or args.rejudge):  # a live run with a failed call is never good
        print("STRICT: " + "; ".join(problems))
        first = next((d["error"] for d in result["dialogues"].values() if d["error"]), None)
        if first:
            print("first error: " + first)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Cost eval: what do prompt caching and the answer cache save? One fixed script runs twice over the HTTP-caching
fixture roadmap, once with both caches on and once with both off (plan decision B8).

`data/cost_script.json` holds nine sessions, no student model, so both runs see identical learner input:
- one tutor-mode session scripted as `start`, `skip` (the answer to a session-start card), then five learner texts
  (the last two are split `dev`, every other item `test`). What runs can differ from the script, and each session's
  record says how: a scripted resume (`skip`) runs only when the previous turn left a card pending, otherwise it is
  listed under `not_run`; a card a text turn raises is answered by a fixed rule (approvals declined, quizzes answered
  "I am not sure."), runs as an extra counted turn and is listed under `auto_answers`. In the recording `start`
  raised no card, so `skip` did not run, and the first text raised an approval card that was declined;
- eight qa sessions with one question each (all `test`): three of them repeat an earlier one, apart from case and
  trailing punctuation, which `answer_cache.normalize` removes. Under the eval's hash embedder only such exact repeats
  can hit the answer cache.

`on` = `PROMPT_CACHE` and the answer cache on, `off` = both off. Personal-fact consent is off throughout (a turn whose
context lists learner facts bypasses the answer cache). Each mode runs all its sessions on one stack, so the answer
cache persists across sessions within a mode, and has its own recordings directory (`recordings/cost/on`, `.../off`):
the request key ignores `cache_control`, so the two modes' requests would collide. A config is `<mode>/<session>`,
which lets the cost guard act after every session. `--split test` runs the test items: the tutor session's prefix
(its dev tail is not run); `dev` runs that session up to its last dev turn, the earlier turns as uncounted setup.

Metrics per mode, over counted turns: `turns`, `completed` (turns without an error event; a cache hit is a completed
turn costing $0), `cost_per_completed_turn_usd` (all counted cost / completed), `prompt_cache_hit_rate` (cache_read /
(cache_read + cache_write + input) tokens from the traces; None with no tokens) and `answer_cache_hits` (`cache_lookup`
spans with `hit`). The report also gives the on-vs-off delta.

    python -m backend.tutor.eval.cost_eval --record --split all   # live, costs money (guard: --max-projected-usd 0.30)
    python -m backend.tutor.eval.cost_eval --strict --split all   # replay; exit 1 on any run problem
    python -m backend.tutor.eval.cost_eval                        # replay of the test split

Run it with DATABASE_URL pointing at a Postgres server: a scratch database is created and dropped."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
from pathlib import Path

from backend.core import config
from backend.tutor.eval.common import CostGuardAbort, llm_mode, run_configs, scratch_engine, write_results
from backend.tutor.eval.tutor_eval import distinct_repeats
from backend.tutor.eval.tutor_stack import new_session, run_turn, set_consent, tutor_stack

HERE = Path(__file__).parent
DATA_FILE = HERE / "data" / "cost_script.json"
RECORDINGS_DIR = HERE / "recordings" / "cost"
RESULTS_DIR = HERE / "results"
MAX_PROJECTED_USD = 0.30
NAME = "cost"
MODES = ("on", "off")
MAX_CARDS_PER_TURN = 4
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@contextlib.contextmanager
def prompt_cache(on: bool):
    """`config.PROMPT_CACHE = on` for the block (`core/llm.py` reads it at call time), restored afterwards."""
    saved = config.PROMPT_CACHE
    config.PROMPT_CACHE = on
    try:
        yield
    finally:
        config.PROMPT_CACHE = saved


def load_sessions() -> list[dict]:
    return json.loads(DATA_FILE.read_text(encoding="utf-8"))["sessions"]


def select_turns(session: dict, split: str) -> tuple[list[dict], int]:
    """The session's turns up to its last one in `split` (all of them for `all`), and how many are selected; turns
    before the last selected one that are not themselves selected still run, as uncounted setup."""
    chosen = [i for i, t in enumerate(session["turns"]) if split in ("all", t["split"])]
    return (session["turns"][:chosen[-1] + 1], len(chosen)) if chosen else ([], 0)


# -- per-turn records and metrics ------------------------------------------------------------------------------------
def turn_record(label: str, r, counted: bool) -> dict:
    t = r.trace or {}
    lookups = [s for s in t.get("spans", []) if s.get("name") == "cache_lookup"]
    return {"input": label, "counted": counted, "error": r.error, "completed": r.error is None,
            "answer_cache_lookup": bool(lookups), "answer_cache_hit": any(s.get("hit") for s in lookups),
            "cost_usd": float(t.get("cost_usd") or 0.0), **{k: int(t.get(k) or 0) for k in TOKEN_KEYS},
            "llm_calls": int(t.get("llm_calls") or 0)}


def metrics(turns: list[dict]) -> dict:
    counted = [t for t in turns if t["counted"]]
    completed = sum(1 for t in counted if t["completed"])
    sums = {k: sum(t[k] for t in counted) for k in TOKEN_KEYS}
    prompt = sums["cache_read_tokens"] + sums["cache_write_tokens"] + sums["input_tokens"]
    cost = sum(t["cost_usd"] for t in counted)
    return {"turns": len(counted), "completed": completed,
            "answer_cache_hits": sum(1 for t in counted if t["answer_cache_hit"]),
            "cost_usd": round(cost, 6),
            "cost_per_completed_turn_usd": cost / completed if completed else None,
            "prompt_cache_hit_rate": sums["cache_read_tokens"] / prompt if prompt else None, **sums}


def deltas(on: dict, off: dict) -> dict:
    """On relative to off in percent (negative: on is lower); None where off is missing or 0."""
    def pct(key: str) -> float | None:
        a, b = on.get(key), off.get(key)
        return None if a is None or not b else (a - b) / b * 100
    return {k: pct(k) for k in ("cost_usd", "cost_per_completed_turn_usd", "prompt_cache_hit_rate",
                                "answer_cache_hits", "input_tokens", "output_tokens", "cache_read_tokens",
                                "cache_write_tokens", "turns", "completed")}


# -- running ---------------------------------------------------------------------------------------------------------
def card_answer(card) -> dict:
    """The fixed answer to a card a text turn raised."""
    kind = card.get("kind") if isinstance(card, dict) else None
    if kind == "session_start":
        return {"choice": "skip"}
    if kind == "approval":
        return {"approved": False, "card": card["id"]}
    if kind == "quiz":
        return {"answers": {q["id"]: "I am not sure." for q in card.get("questions", [])}}
    raise RuntimeError(f"no rule for a {kind!r} card")


def value_kind(value: dict) -> str:
    return next(iter(value))


def _label(turn: dict) -> str:
    if "text" in turn:
        return turn["text"]
    resume = turn.get("resume")
    if isinstance(resume, dict) and "choice" in resume:
        return str(resume["choice"])  # the scripted `skip`
    return next(iter(turn))


async def run_session(stack, session: dict, split: str) -> dict:
    """The session's selected turns on `stack`: {session, session_mode, turns (turn_record), error, cost_usd}. `error` is a
    harness error (a turn raised, in replay: ReplayMiss); the turns before it are kept."""
    turns, selected = select_turns(session, split)
    records: list[dict] = []
    not_run: list[dict] = []  # scripted items that did not run, with the reason
    auto_answers: list[dict] = []  # cards answered by the fixed rule: {after, kind, answer}
    error = None
    chosen = {i for i, t in enumerate(session["turns"]) if split in ("all", t["split"])}
    try:
        sid = await new_session(stack, session["mode"])
        pending = False  # the last turn left a card waiting for an answer
        for i, item in enumerate(turns):
            counted = i in chosen
            if "resume" in item["turn"] and not pending:
                not_run.append({"input": _label(item["turn"]), "counted": counted,
                                "reason": "no card was pending"})
                continue  # the scripted answer to a card that was not raised
            r = await run_turn(stack, sid, item["turn"])
            records.append(turn_record(_label(item["turn"]), r, counted))
            pending = r.interrupt is not None and not r.error
            if "text" in item["turn"]:  # a card a text turn raised is answered by the fixed rule
                for _ in range(MAX_CARDS_PER_TURN):
                    if r.error or r.interrupt is None:
                        break
                    value = card_answer(r.interrupt)
                    auto_answers.append({"after": _label(item["turn"]), "kind": r.interrupt.get("kind"),
                                         "answer": {k: v for k, v in value.items() if k != "card"},  # the card id is random
                                         "counted": counted})
                    r = await run_turn(stack, sid, {"resume": value})
                    records.append(turn_record("resume:" + value_kind(value), r, counted))
                    pending = r.interrupt is not None and not r.error
    except Exception as e:  # noqa: BLE001 - a harness failure is reported, the run goes on
        error = f"{type(e).__name__}: {str(e)[:300]}"
    return {"session": session["id"], "session_mode": session["mode"], "turns": records, "error": error,
            "not_run": not_run, "auto_answers": auto_answers,
            "cost_usd": round(sum(t["cost_usd"] for t in records), 6)}


class ModeRun:
    """One on/off run: its recordings directory, `PROMPT_CACHE`, one stack (so the answer cache persists across the
    mode's sessions) and its own event loop. The stack lives in one task that serves the sessions it is handed, so
    it is entered and left by the same task."""

    def __init__(self, engine, mode: str, provider: str, recordings_dir: Path, split: str):
        self.mode, self.split = mode, split
        rec = Path(recordings_dir) / mode
        if provider == "record" and rec.exists():
            shutil.rmtree(rec)  # a mode's recordings are one run's, never a mix of two
        set_consent(engine, personal=False, raw=False)
        self._ctx = contextlib.ExitStack()
        self._ctx.enter_context(llm_mode(provider, rec))
        self._ctx.enter_context(prompt_cache(mode == "on"))
        self._ctx.enter_context(distinct_repeats())  # spans the mode: a repeated request gets its own recording
        self.loop = asyncio.new_event_loop()
        self._queue: asyncio.Queue | None = None
        try:
            self._ready = self.loop.create_future()
            self._task = self.loop.create_task(self._serve(engine))
            self.loop.run_until_complete(self._ready)
        except BaseException:
            self.close()
            raise

    async def _serve(self, engine) -> None:
        self._queue = asyncio.Queue()
        try:
            async with tutor_stack(engine, settings_overrides={"answer_cache": self.mode == "on"}) as st:
                self._ready.set_result(None)
                while (item := await self._queue.get()) is not None:
                    fut, session = item
                    try:
                        fut.set_result(await run_session(st, session, self.split))
                    except BaseException as e:  # noqa: BLE001
                        fut.set_exception(e)
        except BaseException as e:  # noqa: BLE001 - the stack failed to start or stop
            if not self._ready.done():
                self._ready.set_exception(e)
            else:
                raise

    def run(self, session: dict) -> dict:
        async def submit():
            fut = self.loop.create_future()
            await self._queue.put((fut, session))
            return await fut
        return self.loop.run_until_complete(submit())

    def close(self) -> None:
        try:
            if self._queue is not None and not self._task.done():
                async def stop():
                    await self._queue.put(None)
                    await self._task
                self.loop.run_until_complete(stop())
        finally:
            self.loop.close()
            self._ctx.close()


def run_eval(engine, sessions: list[dict], *, split: str, provider: str, recordings_dir: Path,
             max_projected_usd: float | None) -> dict:
    sessions = [s for s in sessions if select_turns(s, split)[0]]
    by_id = {s["id"]: s for s in sessions}
    configs = [f"{mode}/{s['id']}" for mode in MODES for s in sessions]
    current: list[ModeRun] = []

    def run(config: str) -> dict:
        mode, session_id = config.split("/", 1)
        if not current or current[0].mode != mode:
            if current:
                current.pop().close()
            current.append(ModeRun(engine, mode, provider, recordings_dir, split))
        out = current[0].run(by_id[session_id])
        return {**out, "config": config, "mode": mode}

    try:
        results = run_configs(configs, run, provider=provider, max_projected_usd=max_projected_usd)
    finally:
        if current:
            current.pop().close()
    per_mode = {mode: metrics([t for c, r in results.items() if r["mode"] == mode for t in r["turns"]])
                for mode in MODES}
    return {"eval": NAME, "split": split, "provider": provider, "n": len(results),
            "harness_errors": sum(1 for r in results.values() if r["error"]),
            "cost_usd": round(sum(r["cost_usd"] for r in results.values()), 6),
            "modes": per_mode, "deltas": deltas(per_mode["on"], per_mode["off"]), "configs": results}


# -- report ----------------------------------------------------------------------------------------------------------
def _fmt(key: str, v) -> str:
    if v is None:
        return "n/a"
    if key == "prompt_cache_hit_rate":
        return f"{v:.1%}"
    if key == "cost_per_completed_turn_usd":
        return f"{v:.5f}"
    if key == "cost_usd":
        return f"{v:.4f}"
    return str(v)


def _delta(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.1f}%"


def format_markdown(result: dict) -> str:
    on, off, d = result["modes"]["on"], result["modes"]["off"], result["deltas"]
    cost_line = (f"- recording cost: ${result['cost_usd']:.4f} (both modes)" if result["provider"] == "record"
                 else f"- mode: {result['provider']} (no spend; recorded cost ${result['cost_usd']:.4f} over both modes)")
    lines = [f"# Cost eval (split: {result['split']})", "",
             "`on` = prompt cache and answer cache on, `off` = both off; consent off, one fixed script, hash embedder "
             "(only exact repeats hit the answer cache).", "",
             f"- configs: {result['n']} (mode x session), harness errors: {result['harness_errors']}", cost_line, "",
             "| metric | off | on | delta (on vs off) |", "|---|---|---|---|"]
    for key in ("cost_per_completed_turn_usd", "cost_usd", "prompt_cache_hit_rate", "answer_cache_hits", "turns",
                "completed", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
        lines.append(f"| {key} | {_fmt(key, off.get(key))} | {_fmt(key, on.get(key))} | {_delta(d.get(key))} |")
    configs = result.get("configs") or {}
    if configs:
        lines += ["", "| config | counted turns | cost USD (all turns run) | answer-cache hits | error |", "|---|---|---|---|---|"]
        for name, r in configs.items():
            counted = [t for t in r["turns"] if t["counted"]]
            lines.append(f"| {name} | {len(counted)} | {r['cost_usd']:.4f} | "
                         f"{sum(1 for t in counted if t['answer_cache_hit'])} | {r['error'] or ''} |")
    notes = []
    for name, r in configs.items():
        notes += [f"`{name}`: scripted `{n['input']}` did not run ({n['reason']})" for n in r.get("not_run", [])]
        notes += [f"`{name}`: the {a['kind']} card after `{a['after']}` was auto-answered {json.dumps(a['answer'])} "
                  f"and counted as a turn" for a in r.get("auto_answers", [])]
    if configs:
        lines += ["", "Script notes:" + (" none, the script ran as written." if not notes else ""), ""]
        lines += [f"- {n}" for n in notes]
    return "\n".join(lines) + "\n"


def strict_problems(result: dict) -> list[str]:
    """What makes a run unusable: a session that raised (in replay: a request with no recording), or a mode with no
    completed turn. An error event from the tutor is a measured outcome."""
    problems = []
    if result["harness_errors"]:
        problems.append(f"{result['harness_errors']} session(s) failed in the harness (in replay mode: a request "
                        f"with no recording)")
    problems += [f"mode {m} has no completed turn" for m, v in result["modes"].items() if not v["completed"]]
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--record", action="store_true", help="live Haiku; writes redacted recordings (costs money)")
    p.add_argument("--split", choices=["dev", "test", "all"], default="test")
    p.add_argument("--recordings-dir", type=Path, default=RECORDINGS_DIR)
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--max-projected-usd", type=float, default=MAX_PROJECTED_USD)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--strict", action="store_true", help="exit 1 on any run problem (CI)")
    args = p.parse_args(argv)
    if not args.database_url:
        p.error("DATABASE_URL (or --database-url) is required: the eval needs a Postgres server")
    provider = "record" if args.record else "replay"
    try:
        with scratch_engine(args.database_url) as engine:
            result = run_eval(engine, load_sessions(), split=args.split, provider=provider,
                              recordings_dir=args.recordings_dir, max_projected_usd=args.max_projected_usd)
    except CostGuardAbort as e:
        print(f"ABORTED: {e}")
        return 2
    markdown = format_markdown(result)
    js, md = write_results(NAME, args.split, result, markdown, args.out_dir)
    print(markdown)
    print(f"wrote {js} and {md}")
    problems = strict_problems(result)
    if problems and (args.strict or args.record):
        print("STRICT: " + "; ".join(problems))
        first = next((r["error"] for r in result["configs"].values() if r["error"]), None)
        if first:
            print("first error: " + first)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

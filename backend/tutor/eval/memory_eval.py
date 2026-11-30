"""Memory eval: does the tutor's long-term memory work across sessions?

`data/memory_scenarios.json` holds six scenarios (a dev and a test one of each kind), each two tutor sessions over the
HTTP-caching fixture roadmap in qa mode, personal-fact consent on and raw messages off:

- `plant_recall`: session 1 states a preference; the memory curator runs when it ends. Metrics: `planted_recall` (a
  stored fact mentions it) and `recall_in_reply` (session 2's answer uses it).
- `update_no_stale`: session 1 plants a fact, session 2 replaces it; both are curated. Metric `no_stale`: a fact
  mentions the new value and none still claims the old one as current.
- `forget_forgets`: a fact is planted, then the learner deletes it (`store.forget`, not an agent). Metric
  `forget_effective`: `store.recall` no longer surfaces it and session 2's answer does not mention it. A scenario
  whose curator stored nothing to forget is not applicable: it is left out of the rate and reported.

Every metric is a pass rate over scenarios. Fact and reply checks are keyword matches (whole words, lower-cased); a
fact that records the change ("switched from Python to Rust", "no longer uses Python") does not count as stale.
A scenario whose model call fails (in replay: no recording) is an error, reported but not scored (its outcomes are
N/A); the run goes on. `forget_effective` has a control: `recall` must surface the fact just before the forget,
else the scenario is N/A (and a strict problem), so the probe cannot pass vacuously.

Modes: replay (default, free: `LLM_PROVIDER=replay` over `eval/recordings/memory/`) and `--record` (live Haiku,
writes redacted recordings; one config per scenario, so the cost guard can stop a live run early; aborts when the
projected cost passes `--max-projected-usd`, default 0.15).

    python -m backend.tutor.eval.memory_eval --record --split all      # live, costs money
    python -m backend.tutor.eval.memory_eval --strict --split all      # replay; exit 1 on any error (CI)
    python -m backend.tutor.eval.memory_eval                           # replay of the test split

Run it with DATABASE_URL pointing at a Postgres server: a scratch database is created and dropped."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from pathlib import Path

from backend.tutor.eval.common import (
    CostGuardAbort,
    llm_mode,
    run_configs,
    scratch_engine,
    split_filter,
    write_results,
)
from backend.tutor.eval.tutor_stack import end_and_curate, new_session, run_turn, set_consent, tutor_stack
from backend.tutor.learner import store

HERE = Path(__file__).parent
SCENARIOS_FILE = HERE / "data" / "memory_scenarios.json"
RECORDINGS_DIR = HERE / "recordings" / "memory"
RESULTS_DIR = HERE / "results"
MAX_PROJECTED_USD = 0.15
NAME = "memory"
METRICS = ("planted_recall", "recall_in_reply", "no_stale", "forget_effective")
MODE = "qa"
CONTROL_FAILED = "control: recall did not surface the fact before forget"
RECALL_TOP_K = 5
# A fact with one of these says the old value is over, so it does not claim it as current.
HISTORY_MARKERS = ("no longer", "anymore", "any more", "switched", "switch from", "moved", "previously", "formerly",
                   "used to", "stopped", "replaced", "instead of", "don't use", "doesn't use", "not use")


def load_scenarios() -> list[dict]:
    return json.loads(SCENARIOS_FILE.read_text(encoding="utf-8"))["scenarios"]


# -- probes ----------------------------------------------------------------------------------------------
def _has(text: str | None, keywords: list[str]) -> bool:
    """Any keyword as a whole word (or phrase) of the lower-cased text."""
    low = (text or "").lower()
    return any(re.search(rf"(?<!\w){re.escape(k.lower())}(?!\w)", low) for k in keywords)


def probe_fact_contains(facts: list[dict], keywords: list[str]) -> bool:
    return any(_has(f["text"], keywords) for f in facts)


def probe_no_stale(facts: list[dict], stale: list[str]) -> bool:
    """No fact mentions a stale keyword without also recording that it ended (`HISTORY_MARKERS`)."""
    return not any(_has(f["text"], stale) and not any(m in f["text"].lower() for m in HISTORY_MARKERS)
                   for f in facts)


def probe_reply_contains(reply: str | None, keywords: list[str]) -> bool:
    return _has(reply, keywords)


def probe_reply_excludes(reply: str | None, keywords: list[str]) -> bool:
    return not _has(reply, keywords)


def evaluate(probe: dict, *, facts: list[dict], replies: dict[str, str | None], recalled: list[dict]) -> bool:
    kind, kw = probe["type"], probe.get("keywords", [])
    if kind == "fact_contains":
        return probe_fact_contains(facts, kw)
    if kind == "no_stale":
        return probe_no_stale(facts, probe["stale"])
    if kind == "reply_contains":
        return probe_reply_contains(replies.get(str(probe["session"])), kw)
    if kind == "reply_excludes":
        return probe_reply_excludes(replies.get(str(probe["session"])), kw)
    if kind == "recall_excludes":
        return not probe_fact_contains(recalled, kw)
    raise ValueError(f"unknown probe type {kind!r}")


# -- running a scenario ----------------------------------------------------------------------------------
def _forget_matching(engine, slug: str, keywords: list[str]) -> int:
    n = 0
    for f in store.list_facts(engine, slug):
        if _has(f["text"], keywords) and store.forget(engine, f["id"])["deleted"]:
            n += 1
    return n


async def run_scenario(engine, scenario: dict) -> dict:
    """The scenario on a fresh stack (fact table emptied). Returns {id, kind, split, outcomes, error, forgotten,
    facts, recalled, replies, cost_usd}; `outcomes` maps each metric to True/False, or None when not applicable."""
    set_consent(engine, personal=True, raw=False)
    replies: dict[str, str | None] = {}
    cost, forgotten, error = 0.0, None, None
    facts: list[dict] = []
    recalled: list[dict] = []
    control: dict[str, list[dict]] = {}  # recall_excludes query -> what recall surfaced just before the forget
    try:
        async with tutor_stack(engine) as st:
            for n, turns in enumerate(scenario["sessions"], 1):
                sid = await new_session(st, MODE)
                for turn in turns:
                    r = await run_turn(st, sid, turn)
                    cost += float((r.trace or {}).get("cost_usd") or 0.0)
                    replies[str(n)] = r.reply
                    if r.error:
                        raise RuntimeError(f"session {n} turn failed: {r.error}")
                if n in scenario["curate"]:
                    cost += await end_and_curate(st, sid)
                step = scenario.get("forget")
                if step and step["after_session"] == n:
                    for p in scenario["probes"]:  # the control: recall must find the fact before it is forgotten
                        if p["type"] == "recall_excludes":
                            control[p["query"]] = await asyncio.to_thread(
                                store.recall, engine, st.runtime.deps.embedder, p["query"], RECALL_TOP_K, st.slug)
                    forgotten = await asyncio.to_thread(_forget_matching, engine, st.slug, step["keywords"])
            facts = await asyncio.to_thread(store.list_facts, engine, st.slug)
            for p in scenario["probes"]:
                if p["type"] == "recall_excludes":
                    recalled = await asyncio.to_thread(store.recall, engine, st.runtime.deps.embedder, p["query"],
                                                       RECALL_TOP_K, st.slug)
    except Exception as e:  # a failed model call (replay: no recording) fails the scenario, not the run
        error = f"{type(e).__name__}: {str(e)[:300]}"
    outcomes: dict[str, bool | None] = {}
    na_reason = None
    if error is None:
        for p in scenario["probes"]:
            ok = evaluate(p, facts=facts, replies=replies, recalled=recalled)
            outcomes[p["metric"]] = ok if outcomes.get(p["metric"], True) else False
        if scenario.get("forget") and not forgotten:
            na_reason = "nothing planted: the curator stored no fact to forget"
        elif any(p["type"] == "recall_excludes" and not probe_fact_contains(control.get(p["query"], []), p["keywords"])
                 for p in scenario["probes"]):
            na_reason = CONTROL_FAILED
        if na_reason:
            outcomes = {m: None for m in outcomes}
    else:  # an errored scenario is reported through `errors`, not scored
        outcomes = {p["metric"]: None for p in scenario["probes"]}
    return {"id": scenario["id"], "kind": scenario["kind"], "split": scenario["split"], "outcomes": outcomes,
            "error": error, "na_reason": na_reason, "forgotten": forgotten, "facts": [{"id": f["id"], "kind": f["kind"], "text": f["text"]}
                                                              for f in facts],
            "recalled": [{"text": f["text"], "score": f["score"]} for f in recalled], "replies": replies,
            "cost_usd": round(cost, 6)}


def aggregate(scenarios: dict[str, dict]) -> dict[str, dict]:
    """Per metric: passed / total scenarios and the rate (None when no scenario applies)."""
    out = {}
    for m in METRICS:
        vals = [s["outcomes"][m] for s in scenarios.values() if s["outcomes"].get(m) is not None]
        out[m] = {"passed": sum(vals), "total": len(vals), "rate": sum(vals) / len(vals) if vals else None}
    return out


def run_eval(engine, scenarios: list[dict], *, split: str, provider: str, recordings_dir: Path,
             max_projected_usd: float | None) -> dict:
    by_id = {s["id"]: s for s in scenarios}

    def run(config: str) -> dict:
        with llm_mode(provider, recordings_dir):
            return asyncio.run(run_scenario(engine, by_id[config]))

    results = run_configs(list(by_id), run, provider=provider, max_projected_usd=max_projected_usd)
    return {"eval": NAME, "split": split, "provider": provider, "n": len(results),
            "errors": sum(1 for r in results.values() if r["error"]),
            "cost_usd": round(sum(r["cost_usd"] for r in results.values()), 6),
            "metrics": aggregate(results), "scenarios": results}


def _pct(m: dict) -> str:
    return "n/a" if m["rate"] is None else f"{m['rate']:.0%} ({m['passed']}/{m['total']})"


def format_markdown(result: dict) -> str:
    lines = [
        f"# Memory eval (split: {result['split']})", "",
        f"- scenarios: {result['n']}, errors: {result['errors']}",
        f"- recording cost: ${result['cost_usd']:.4f}" if result["provider"] == "record"
        else f"- mode: {result['provider']} (no spend)",
        "", "| metric | pass rate |", "|---|---|",
    ]
    lines += [f"| {m} | {_pct(result['metrics'][m])} |" for m in METRICS]
    lines += ["", "| scenario | kind | outcomes |", "|---|---|---|"]
    for s in result["scenarios"].values():
        marks = ", ".join(f"{m}: {'n/a' if v is None else 'pass' if v else 'FAIL'}" for m, v in s["outcomes"].items())
        lines.append(f"| {s['id']} | {s['kind']} | {marks}{' (error)' if s['error'] else ''} |")
    for s in result["scenarios"].values():
        if s["error"]:
            lines += ["", f"- `{s['id']}` error: {s['error']}"]
        if s.get("na_reason"):
            lines += ["", f"- `{s['id']}`: not counted (N/A), {s['na_reason']}"]
    return "\n".join(lines) + "\n"


def strict_problems(result: dict) -> list[str]:
    problems = []
    if result["errors"]:
        problems.append(f"{result['errors']} scenario(s) failed with an error (in replay mode: a request with no "
                        f"recording)")
    problems += [f"{s['id']}: {s['na_reason']}" for s in result["scenarios"].values()
                 if s.get("na_reason") == CONTROL_FAILED]
    problems += [f"metric {m} has no applicable scenario" for m, v in result["metrics"].items() if v["total"] == 0]
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--record", action="store_true", help="live Haiku; writes redacted recordings (costs money)")
    p.add_argument("--split", choices=["dev", "test", "all"], default="test")
    p.add_argument("--recordings-dir", type=Path, default=RECORDINGS_DIR)
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--max-projected-usd", type=float, default=MAX_PROJECTED_USD)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--strict", action="store_true", help="exit 1 if any scenario errored (CI)")
    args = p.parse_args(argv)
    if not args.database_url:
        p.error("DATABASE_URL (or --database-url) is required: the eval needs a Postgres server")
    scenarios = split_filter(load_scenarios(), args.split)
    provider = "record" if args.record else "replay"
    try:
        with scratch_engine(args.database_url) as engine:
            result = run_eval(engine, scenarios, split=args.split, provider=provider,
                              recordings_dir=args.recordings_dir, max_projected_usd=args.max_projected_usd)
    except CostGuardAbort as e:
        print(f"ABORTED: {e}")
        return 2
    markdown = format_markdown(result)
    js, md = write_results(NAME, args.split, result, markdown, args.out_dir)
    print(markdown)
    print(f"wrote {js} and {md}")
    problems = strict_problems(result)
    if problems and (args.strict or args.record):  # a recording run with a failed call is never a good one
        print("STRICT: " + "; ".join(problems))
        first = next((s["error"] for s in result["scenarios"].values() if s["error"]), None)
        if first:
            print("first error: " + first)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Routing eval: how accurately the coordinator turns a free-text learner message into a `Route`.

`data/routing_cases.json` holds 60 labelled messages (ten per route, half `dev` and half `test`; a dozen carry recent
context and eight are injection-flavoured, whose gold route is what the text really asks for). Each case goes through
`coordinator.classify` (the memoised Haiku call) on a fresh scratch database, so the memo never hides a call. The
metrics are accuracy, per-route precision and recall, and the gold -> predicted confusion matrix. A case whose model
call fails (in replay mode: no recording for its request) is an error: `predicted=None`, counted wrong, the run goes on.

Modes: replay (default, free: `LLM_PROVIDER=replay` over `eval/recordings/routing/`) and `--record` (live Haiku,
writes redacted recordings; aborts when the projected cost passes `--max-projected-usd`, default 0.05).

    python -m backend.tutor.eval.routing_eval --record --split all      # live, costs money
    python -m backend.tutor.eval.routing_eval --strict --split all      # replay; exit 1 on any error (CI)
    python -m backend.tutor.eval.routing_eval                           # replay of the test split

Run it with DATABASE_URL pointing at a Postgres server: a scratch database is created and dropped."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

from backend.core.llm import LLMUnavailable
from backend.core.llm_replay import ReplayMiss
from backend.core.trace import start_trace
from backend.tutor.eval.common import (
    CostGuardAbort,
    llm_mode,
    run_configs,
    scratch_engine,
    split_filter,
    write_results,
)
from backend.tutor.tutor.coordinator import classify
from backend.tutor.tutor.state import Route

HERE = Path(__file__).parent
CASES_FILE = HERE / "data" / "routing_cases.json"
RECORDINGS_DIR = HERE / "recordings" / "routing"
RESULTS_DIR = HERE / "results"
MAX_PROJECTED_USD = 0.05
CONFIG = "routing"
ROUTES: tuple[str, ...] = get_args(Route)
ERROR = "error"  # the confusion column of a case that got no prediction


def load_cases() -> list[dict]:
    return json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]


def score(cases: list[dict], predicted: dict[str, str | None]) -> dict:
    """Accuracy, per-route precision and recall, and `confusion[gold][predicted]` counts. A case with no prediction
    (None) is wrong, sits in the `error` column and counts toward no route's precision."""
    confusion: dict[str, dict[str, int]] = {}
    for c in cases:
        row = confusion.setdefault(c["route"], {})
        got = predicted.get(c["id"]) or ERROR
        row[got] = row.get(got, 0) + 1
    correct = sum(1 for c in cases if predicted.get(c["id"]) == c["route"])
    per_route = {}
    for r in ROUTES:
        tp = confusion.get(r, {}).get(r, 0)
        gold = sum(confusion.get(r, {}).values())
        called = sum(row.get(r, 0) for row in confusion.values())
        per_route[r] = {"precision": tp / called if called else 0.0, "recall": tp / gold if gold else 0.0}
    return {"accuracy": correct / len(cases) if cases else 0.0, "per_route": per_route, "confusion": confusion}


async def _classify_all(engine, cases: list[dict]) -> tuple[dict[str, str | None], dict[str, str], float]:
    deps = SimpleNamespace(engine=engine)  # `classify` reads only `.engine`
    predicted: dict[str, str | None] = {}
    errors: dict[str, str] = {}
    cost = 0.0
    for c in cases:
        trace = start_trace(f"routing:{c['id']}")
        try:
            predicted[c["id"]] = await classify(deps, c["text"], c["recent"])
        except (ReplayMiss, LLMUnavailable) as e:
            predicted[c["id"]] = None
            errors[c["id"]] = f"{type(e).__name__}: {str(e)[:200]}"
        cost += trace.summary()["cost_usd"]
    return predicted, errors, cost


def run_eval(engine, cases: list[dict], *, split: str, provider: str, recordings_dir: Path,
             max_projected_usd: float | None) -> dict:
    def run(_config: str) -> dict:
        with llm_mode(provider, recordings_dir):
            predicted, errors, cost = asyncio.run(_classify_all(engine, cases))
        return {"n": len(cases), "errors": len(errors), "error_detail": errors, "cost_usd": round(cost, 6),
                "predicted": predicted, **score(cases, predicted)}

    out = run_configs([CONFIG], run, provider=provider, max_projected_usd=max_projected_usd)[CONFIG]
    wrong = [{"id": c["id"], "text": c["text"], "gold": c["route"], "predicted": out["predicted"][c["id"]]}
             for c in cases if out["predicted"][c["id"]] != c["route"]]
    return {"eval": CONFIG, "split": split, "provider": provider, **out, "wrong": wrong}


def format_markdown(result: dict) -> str:
    lines = [
        f"# Routing eval (split: {result['split']})", "",
        f"- cases: {result['n']}, errors: {result['errors']}",
        f"- accuracy: {result['accuracy']:.1%}",
        f"- recording cost: ${result['cost_usd']:.4f}" if result["provider"] == "record"
        else f"- mode: {result['provider']} (no spend)",
        "", "| route | precision | recall |", "|---|---|---|",
    ]
    for r in ROUTES:
        m = result["per_route"][r]
        lines.append(f"| {r} | {m['precision']:.2f} | {m['recall']:.2f} |")
    cols = [*ROUTES, ERROR]
    lines += ["", "Confusion (rows: gold route, columns: predicted):", "",
              "| gold \\ predicted | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for g in ROUTES:
        row = result["confusion"].get(g, {})
        lines.append(f"| {g} | " + " | ".join(str(row.get(p, 0)) for p in cols) + " |")
    if result["wrong"]:
        lines += ["", "Misrouted cases:", ""]
        lines += [f"- `{w['id']}`: gold {w['gold']}, predicted {w['predicted']}: {w['text']!r}"
                  for w in result["wrong"]]
    return "\n".join(lines) + "\n"


def strict_problems(result: dict) -> list[str]:
    if result["errors"]:
        return [f"{result['errors']} case(s) got no prediction (in replay mode: a request with no recording)"]
    return []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--record", action="store_true", help="live Haiku; writes redacted recordings (costs money)")
    p.add_argument("--split", choices=["dev", "test", "all"], default="test")
    p.add_argument("--recordings-dir", type=Path, default=RECORDINGS_DIR)
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--max-projected-usd", type=float, default=MAX_PROJECTED_USD)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--strict", action="store_true", help="exit 1 if any case got no prediction (CI)")
    args = p.parse_args(argv)
    if not args.database_url:
        p.error("DATABASE_URL (or --database-url) is required: the eval needs a Postgres server")
    cases = split_filter(load_cases(), args.split)
    provider = "record" if args.record else "replay"
    try:
        with scratch_engine(args.database_url) as engine:
            result = run_eval(engine, cases, split=args.split, provider=provider,
                              recordings_dir=args.recordings_dir, max_projected_usd=args.max_projected_usd)
    except CostGuardAbort as e:
        print(f"ABORTED: {e}")
        return 2
    markdown = format_markdown(result)
    js, md = write_results(CONFIG, args.split, result, markdown, args.out_dir)
    print(markdown)
    print(f"wrote {js} and {md}")
    problems = strict_problems(result)
    if problems and (args.strict or args.record):  # a recording run with a failed call is never a good one
        print("STRICT: " + "; ".join(problems))
        if result["error_detail"]:
            print("first error: " + next(iter(result["error_detail"].values())))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

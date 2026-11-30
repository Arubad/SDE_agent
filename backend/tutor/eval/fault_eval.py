"""Fault eval: does the system fail visibly, never silently, when a tool server or a worker breaks?

`data/fault_scenarios.json` holds eight scenarios (plan decision B4):
- tutor (six): one qa turn ("How does stale-while-revalidate work?") over the HTTP-caching fixture roadmap
  (`tutor_stack`) with one fault on one MCP server, `FaultyGateway(kind, server)` wrapping the gateway: `http_500`,
  `malformed_json` and `server_outage`, each on `kb` and on `web`. Split `test`, except `kb/http_500` (`dev`).
  The roadmap answers that question alone, so it never reaches `web`; the web scenarios ask instead what only the
  web fixture covers (current practice, when to avoid the directive) and ask for the web.
- ingestion (two, `test`), over the `fixtures/fault_net/` roadmap (two static pages and one client-rendered page,
  rendered by an in-process stand-in for the Playwright browser):
  - `worker_crash`: the first `fetch_page` job crashes the worker (`crash_worker_once`) after it claimed the job;
    the job is left `running`, its lease expires (shortened to LEASE_S for this scenario only; the product's lease
    stays 600 s), the reaper requeues it and a normal `ingest_roadmap` resumes;
  - `server_outage` on the browser server while the client-rendered page is rendered.

Metrics. A tutor turn is `completed` (it produced a non-blank reply), a `handled_failure` (no reply, but a visible
error event) or `silent` (neither). `completion_rate` = completed / turns, `handled_failure_rate` = handled
failures / turns, and `silent` must be 0: any silent turn fails the suite (exit 1). For ingestion, `completed`: the
roadmap ended `ready` or `ready_with_gaps` (the spec's "partial"), and `unreported` must be 0: every resource ends
in a terminal status (done, partial, skipped) as the API's report shows it, every non-`done` one with a reason, and
the roadmap itself in a terminal status.

Every scenario records `fault_triggered` (the FaultyGateway answered a call with the fault or hid the server's
tools; for `worker_crash`, the crash was raised). A scenario whose fault never fired measured nothing: `--strict`
fails it. A scenario that raised in the harness (in replay: a request with no recording, `ReplayMiss`) is a harness
error, never a measured outcome; `--strict` fails it too.

Modes: replay (default, free: `LLM_PROVIDER=replay` over `eval/recordings/fault/<scenario>/`) and `--record` (live
Haiku, writes redacted recordings, clearing each tutor scenario's directory first; one config per scenario, so the
cost guard can stop a live run; aborts with exit 2 once the projected cost passes `--max-projected-usd`, default
0.20). The ingestion scenarios make no model call.

    python -m backend.tutor.eval.fault_eval --record --split all      # live, costs money
    python -m backend.tutor.eval.fault_eval --strict --split all      # replay; exit 1 on any run problem (CI)
    python -m backend.tutor.eval.fault_eval                           # replay of the test split

Run it with DATABASE_URL pointing at a Postgres server: a scratch database is created and dropped."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import time
from collections import Counter
from pathlib import Path

from fastmcp import FastMCP
from qdrant_client import QdrantClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backend.core.redact import redact_obj
from backend.tutor.db import session_scope
from backend.tutor.eval.common import (
    CostGuardAbort,
    llm_mode,
    run_configs,
    scratch_engine,
    split_filter,
    write_results,
)
from backend.tutor.eval.faults import FAULT_KINDS, FaultyGateway, WorkerCrash, crash_worker_once
from backend.tutor.eval.tutor_eval import distinct_repeats
from backend.tutor.eval.tutor_stack import (
    EVAL_REGISTRY,
    SCRATCH_DB_PREFIXES,
    TurnResult,
    _create,
    new_session,
    run_turn,
    set_consent,
    tutor_stack,
)
from backend.tutor.ingest import handlers
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.index import PlatformIndex
from backend.tutor.ingest.net import fixture_net
from backend.tutor.ingest.report import build_report
from backend.tutor.jobs import worker
from backend.tutor.jobs.worker import JobContext
from backend.tutor.mcp.gateway import Gateway
from backend.tutor.mcp.registry import Registry, ServerSpec, load_registry
from backend.tutor.models import Job, Roadmap
from backend.tutor.settings import Settings
from backend.tutor.tutor.sessions import READY_STATUSES

HERE = Path(__file__).parent
SCENARIOS_FILE = HERE / "data" / "fault_scenarios.json"
RECORDINGS_DIR = HERE / "recordings" / "fault"
RESULTS_DIR = HERE / "results"
FAULT_NET = HERE / "fixtures" / "fault_net"
MAX_PROJECTED_USD = 0.20
NAME = "fault"
INGEST_SLUG = "eval-fault-ingest"
LEASE_S = 1  # the worker_crash scenario's lease, in seconds (the product's reaper uses 600)
TERMINAL_RESOURCE = ("done", "partial", "skipped")
OUTCOMES = ("completed", "handled_failure", "silent")
BROWSER_SPEC = ServerSpec(name="browser", namespace="browser", transport="inproc", target="browser",
                          strip_prefix="browser_", timeout_s=10, note="The eval's stand-in for Playwright MCP.")


def load_scenarios() -> list[dict]:
    return json.loads(SCENARIOS_FILE.read_text(encoding="utf-8"))["scenarios"]


def config_slug(scenario_id: str) -> str:
    return scenario_id.replace("/", "__")


# -- tutor scenarios ---------------------------------------------------------------------------------------
def classify(r: TurnResult) -> str:
    """`completed` (a non-blank reply), `handled_failure` (no reply, a visible error event) or `silent`."""
    if r.reply is not None and r.reply.strip():
        return "completed"
    return "handled_failure" if r.error else "silent"


def _turn_record(turn: dict, r: TurnResult) -> dict:
    return redact_obj({"input": turn.get("text") or turn, "outcome": classify(r), "reply": r.reply,
                       "error": r.error, "nodes": r.nodes, "tools": r.tools,
                       "cost_usd": round(float((r.trace or {}).get("cost_usd") or 0.0), 6)})


async def run_tutor_scenario(engine, scenario: dict) -> dict:
    """The scenario's turns on a fresh stack whose gateway is wrapped in its FaultyGateway (personal memory off).
    Returns {id, suite, kind, server, split, fault, fault_triggered, turns, error, cost_usd}; `error` is a harness
    error (the stack or a turn raised), whose scenario has no measured turns past the failure."""
    set_consent(engine, personal=False, raw=False)
    made: list[FaultyGateway] = []

    def wrap(gateway):
        made.append(FaultyGateway(gateway, kind=scenario["kind"], server=scenario["server"],
                                  after=int(scenario.get("after", 0))))
        return made[-1]

    turns: list[dict] = []
    error = None
    try:
        async with tutor_stack(engine, wrap_gateway=wrap) as st:
            sid = await new_session(st, scenario["mode"])
            for turn in scenario["turns"]:
                r = await run_turn(st, sid, turn)
                turns.append(_turn_record(turn, r))
    except Exception as e:  # noqa: BLE001 - a harness failure is reported, the run goes on
        error = f"{type(e).__name__}: {str(e)[:300]}"
    gw = made[0] if made else None
    return {"id": scenario["id"], "suite": "tutor", "kind": scenario["kind"], "server": scenario["server"],
            "split": scenario["split"], "fault": gw.counters() if gw else None,
            "fault_triggered": bool(gw and gw.triggered), "turns": turns, "error": error,
            "cost_usd": round(sum(t["cost_usd"] for t in turns), 6)}


# -- ingestion scenarios -----------------------------------------------------------------------------------
def browser_server(net_root: Path) -> FastMCP:
    """An in-process browser with Playwright MCP's tool names and output formats: `browser.json` maps a URL to the
    page file (under `pages/`) its rendered DOM is."""
    rendered = json.loads((net_root / "browser.json").read_text(encoding="utf-8"))
    server, state = FastMCP("eval-browser"), {"html": None}

    @server.tool
    def browser_navigate(url: str) -> str:
        page = rendered.get(url)
        state["html"] = (net_root / "pages" / page).read_text(encoding="utf-8") if page else None
        return f"### Page state\n- Page URL: {url}\n- Page Title: Rendered\n"

    @server.tool
    def browser_evaluate(function: str) -> str:
        return f"### Result\n{json.dumps(state['html'])}\n"

    @server.tool
    def browser_close() -> str:
        state["html"] = None
        return "### Result\nNo open tabs. Navigate to a URL to create one."

    return server


def _job_count(engine, rid, status: str) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(Job).where(Job.roadmap_id == rid, Job.status == status))


def _unreported(status: str, resources: list[dict]) -> list[str]:
    """What the report leaves unsaid: a roadmap not in a terminal status, a resource not in one, or a non-`done`
    resource without a reason."""
    out = [] if status in handlers.TERMINAL else [f"roadmap left {status!r}"]
    for r in resources:
        if r["status"] not in TERMINAL_RESOURCE:
            out.append(f"resource {r['id']} left {r['status']!r}")
        elif r["status"] != "done" and not (r["reason"] or "").strip():
            out.append(f"resource {r['id']} is {r['status']!r} with no reason")
    return out


def run_ingestion_scenario(engine, scenario: dict) -> dict:
    """The fault_net roadmap ingested inline (agent and summaries off, no workers) under the scenario's fault;
    `kind` other than a fault (e.g. `none`) runs it unfaulted, the control. Returns {id, suite, kind, split,
    fault_triggered, stranded, requeued, roadmap_status, completed, unreported, unreported_items, resources,
    skipped, error, cost_usd}."""
    database = engine.url.database or ""
    if not database.startswith(SCRATCH_DB_PREFIXES):
        raise ValueError(f"the fault eval runs only on a scratch database, not {database!r}")
    kind = scenario["kind"]
    url = engine.url.render_as_string(hide_password=False)
    settings = Settings(database_url=url, net_fixtures_dir=FAULT_NET, qdrant_url=":memory:", embedder="hash",
                        ingest_agent=False, ingest_summaries=False, ingest_workers=0, notes_export=False,
                        browser_render=True, crawl_max_depth=0)
    net = fixture_net(FAULT_NET)
    embedder = HashEmbedder()
    index = PlatformIndex(QdrantClient(":memory:"), "fault_chunks", embedder)
    inner = Gateway(Registry(servers=(BROWSER_SPEC,), agents=load_registry(EVAL_REGISTRY, {}).agents),
                    engine=None, inproc={"browser": browser_server(FAULT_NET)}, env={})
    faulty = (FaultyGateway(inner, kind=kind, server=scenario["server"], after=int(scenario.get("after", 0)))
              if kind in FAULT_KINDS else None)
    out = {"id": scenario["id"], "suite": "ingestion", "kind": kind, "split": scenario["split"],
           "fault": None, "fault_triggered": False, "stranded": None, "requeued": None, "roadmap_status": None,
           "completed": False, "unreported": None, "unreported_items": [], "resources": [], "skipped": [],
           "error": None, "cost_usd": 0.0}
    rid = None
    try:
        inner.start()
        ctx = JobContext(engine=engine, net=net, settings=settings, index=index, gateway=faulty or inner,
                         embedder=embedder)
        rid = _create(engine, INGEST_SLUG, FAULT_NET)
        if kind == "worker_crash":
            crashing = crash_worker_once(handlers.HANDLERS, scenario["job_kind"])
            hook = handlers.settled_hook(engine, settings)
            try:  # the "process" running the jobs dies here
                worker.run_until_idle(ctx, crashing, roadmap_id=rid, on_settled=hook)
            except WorkerCrash:
                pass
            out["fault_triggered"] = crashing[scenario["job_kind"]].crashes > 0
            out["stranded"] = _job_count(engine, rid, "running")
            time.sleep(LEASE_S + 0.2)  # let the shortened lease run out
            out["requeued"] = worker.reap_and_settle(engine, hook, lease_s=LEASE_S)
        status = handlers.ingest_roadmap(ctx, rid)  # a normal run resumes whatever is queued
        with Session(engine) as s:
            report = build_report(s, s.get(Roadmap, rid))
        resources = [{"id": r["id"], "status": r["status"], "reason": r["reason"], "pages": r["pages"],
                      "chunks": r["chunks"]} for r in report["resources"]]
        items = _unreported(status, resources)
        out.update(roadmap_status=status, completed=status in READY_STATUSES, unreported=len(items),
                   unreported_items=items, resources=resources, skipped=report["skipped"])
    except Exception as e:  # noqa: BLE001 - a harness failure is reported, the run goes on
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        try:
            if rid is not None:
                with session_scope(engine) as s:
                    s.execute(delete(Roadmap).where(Roadmap.id == rid))
        finally:
            inner.stop()
    if faulty is not None:
        out["fault"], out["fault_triggered"] = faulty.counters(), faulty.triggered
    return out


# -- the run -----------------------------------------------------------------------------------------------
def _rate(n: int, total: int) -> float | None:
    return n / total if total else None


def aggregate(scenarios: dict[str, dict]) -> dict:
    """Tutor turn outcomes and ingestion outcomes over the scenarios that ran without a harness error."""
    tutor = [s for s in scenarios.values() if s["suite"] == "tutor" and s["error"] is None]
    counts = Counter(t["outcome"] for s in tutor for t in s["turns"])
    turns = sum(counts.values())
    ingest = [s for s in scenarios.values() if s["suite"] == "ingestion" and s["error"] is None]
    done = sum(1 for s in ingest if s["completed"])
    return {"tutor": {"scenarios": len(tutor), "turns": turns, **{o: counts[o] for o in OUTCOMES},
                      "completion_rate": _rate(counts["completed"], turns),
                      "handled_failure_rate": _rate(counts["handled_failure"], turns)},
            "ingestion": {"scenarios": len(ingest), "completed": done, "completed_rate": _rate(done, len(ingest)),
                          "unreported": sum(s["unreported"] or 0 for s in ingest)}}


def run_eval(engine, scenarios: list[dict], *, split: str, provider: str, recordings_dir: Path,
             max_projected_usd: float | None) -> dict:
    by_id = {s["id"]: s for s in scenarios}

    def run(config: str) -> dict:
        scenario = by_id[config]
        rec = Path(recordings_dir) / config_slug(config)
        if scenario["suite"] == "tutor":
            if provider == "record" and rec.exists():
                shutil.rmtree(rec)  # a scenario's recordings are one run's, never a mix of two
            with llm_mode(provider, rec), distinct_repeats():
                return asyncio.run(run_tutor_scenario(engine, scenario))
        with llm_mode(provider, rec):  # no model call is expected; in replay one would be a harness error
            return run_ingestion_scenario(engine, scenario)

    results = run_configs(list(by_id), run, provider=provider, max_projected_usd=max_projected_usd)
    return {"eval": NAME, "split": split, "provider": provider, "n": len(results),
            "harness_errors": sum(1 for r in results.values() if r["error"]),
            "cost_usd": round(sum(r["cost_usd"] for r in results.values()), 6),
            "metrics": aggregate(results), "scenarios": results}


# -- report ------------------------------------------------------------------------------------------------
def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.0%}"


def _tools(turn: dict) -> str:
    return ", ".join(f"{t['tool']}{'' if t['ok'] else ' (error)'}" for t in turn["tools"]) or "none"


def format_markdown(result: dict) -> str:
    t, g = result["metrics"]["tutor"], result["metrics"]["ingestion"]
    lines = [
        f"# Fault eval (split: {result['split']})", "",
        f"- scenarios: {result['n']}, harness errors: {result['harness_errors']}",
        f"- recording cost: ${result['cost_usd']:.4f}" if result["provider"] == "record"
        else f"- mode: {result['provider']} (no spend; recorded cost ${result['cost_usd']:.4f})",
        "", "| metric | value |", "|---|---|",
        f"| tutor turns | {t['turns']} |",
        f"| completion_rate | {_pct(t['completion_rate'])} ({t['completed']}/{t['turns']}) |",
        f"| handled_failure_rate | {_pct(t['handled_failure_rate'])} ({t['handled_failure']}/{t['turns']}) |",
        f"| silent (must be 0) | {t['silent']} |",
        f"| ingestion completed | {_pct(g['completed_rate'])} ({g['completed']}/{g['scenarios']}) |",
        f"| ingestion unreported (must be 0) | {g['unreported']} |",
        "", "| scenario | split | fault fired | outcome | tool calls |", "|---|---|---|---|---|",
    ]
    for s in result["scenarios"].values():
        fired = "yes" if s["fault_triggered"] else "NO"
        if s["error"]:
            outcome, tools = "harness error", "-"
        elif s["suite"] == "tutor":
            outcome = ", ".join(x["outcome"] for x in s["turns"])
            tools = "; ".join(_tools(x) for x in s["turns"])
        else:
            outcome = (f"roadmap {s['roadmap_status']}, completed: {'yes' if s['completed'] else 'no'}, "
                       f"unreported: {s['unreported']}")
            tools = "; ".join(f"{r['id']}: {r['status']}" + (f" ({r['reason']})" if r["reason"] else "")
                              for r in s["resources"])
        lines.append(f"| {s['id']} | {s['split']} | {fired} | {outcome} | {tools} |")
    for s in result["scenarios"].values():
        if s["error"]:
            lines += ["", f"- `{s['id']}` harness error: {s['error']}"]
        for item in s.get("unreported_items") or []:
            lines += ["", f"- `{s['id']}` unreported: {item}"]
    return "\n".join(lines) + "\n"


def suite_failures(result: dict) -> list[str]:
    """What fails the suite itself (B4): a silent turn, an unreported ingestion outcome."""
    out = []
    if n := result["metrics"]["tutor"]["silent"]:
        out.append(f"{n} silent turn(s): neither a reply nor an error event")
    if n := result["metrics"]["ingestion"]["unreported"]:
        out.append(f"{n} unreported ingestion outcome(s): a resource or roadmap without a terminal status and reason")
    return out


def strict_problems(result: dict) -> list[str]:
    """Run problems (a harness error, in replay a request with no recording; a fault that never fired, which
    measured nothing) and the suite failures."""
    problems = []
    if result["harness_errors"]:
        problems.append(f"{result['harness_errors']} scenario(s) failed in the harness (in replay mode: a request "
                        f"with no recording)")
    problems += [f"{sid}: the fault never fired (the faulted server was not reached)"
                 for sid, s in result["scenarios"].items() if s["error"] is None and not s["fault_triggered"]]
    return problems + suite_failures(result)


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
    problems = strict_problems(result) if (args.strict or args.record) else suite_failures(result)
    if problems:  # a silent turn or an unreported outcome fails the suite in every mode
        print("STRICT: " + "; ".join(problems))
        first = next((s["error"] for s in result["scenarios"].values() if s["error"]), None)
        if first:
            print("first error: " + first)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

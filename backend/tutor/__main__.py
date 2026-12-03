"""Run the platform API, or work on one roadmap from the command line.

    python -m backend.tutor [--create-db]                 serve the API
    python -m backend.tutor ingest <slug> [--until-idle]  run the ingestion workers in the foreground
    python -m backend.tutor recheck <slug>                re-check every resource URL (ok / changed / dead)
    python -m backend.tutor report <slug>                 print the ingestion report as JSON
    python -m backend.tutor import-sde [--limit N]        import the demo SDE knowledge base as roadmap sde-mastery
    python -m backend.tutor mcp <server> [--no-workers]   serve one own MCP server (knowledge, learner, ingestion,
                                                          web) on stdio, for Claude Desktop / Claude Code
    python -m backend.tutor demo export-seed|import-seed|start|status   live-demo seed and state (see `demo -h`)
    python -m backend.tutor mcp-check [--json]            connect to every registry server and report its health
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _context(settings):
    """The API's job dependencies, the MCP gateway included (started; stop it and dispose the engine when done),
    so a CLI ingest renders `needs_browser` pages too."""
    from backend.tutor.db import make_engine, migrate
    from backend.tutor.ingest.embed import make_embedder
    from backend.tutor.ingest.handlers import settled_hook
    from backend.tutor.ingest.index import make_index
    from backend.tutor.ingest.net import make_net
    from backend.tutor.jobs.worker import JobContext
    from backend.tutor.mcp.build import build_gateway

    migrate(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        net, embedder = make_net(settings, engine), make_embedder(settings)
        index = make_index(settings, embedder)
        gateway = build_gateway(engine, net, index, embedder, settings, settled_hook(engine, settings))
    except BaseException:
        engine.dispose()
        raise
    gateway.start()  # a loop thread only: no server is contacted before its first use
    return JobContext(engine=engine, net=net, settings=settings, index=index, gateway=gateway)


def _roadmap_id(engine, slug: str):
    from backend.tutor.db import session_scope
    from backend.tutor.repo import get_roadmap_by_slug

    with session_scope(engine) as s:
        r = get_roadmap_by_slug(s, slug)
        if r is None:
            sys.exit(f"No roadmap '{slug}'")
        return r.id, r.status


def _command(args, settings) -> None:
    from sqlalchemy.orm import Session

    from backend.tutor.ingest import handlers
    from backend.tutor.ingest.report import build_report
    from backend.tutor.models import Roadmap

    ctx = _context(settings)
    try:
        rid, status = _roadmap_id(ctx.engine, args.slug)
        if args.command == "ingest":
            if status in ("draft", "parsed"):
                sys.exit(f"Roadmap '{args.slug}' is '{status}'; approve it before ingesting.")
            final = handlers.ingest_roadmap(ctx, rid, until_idle=args.until_idle,
                                            workers=settings.ingest_workers)
            print(json.dumps({"slug": args.slug, "status": final}))
        elif args.command == "recheck":
            out = handlers.recheck_roadmap(ctx, rid)
            print(json.dumps({k: v["status"] for k, v in out.items()}, indent=2))
        else:
            with Session(ctx.engine) as s:
                print(json.dumps(build_report(s, s.get(Roadmap, rid)), indent=2))
    finally:
        ctx.gateway.stop()
        ctx.engine.dispose()


def _demo(args, settings) -> None:
    """`demo` commands. stdout carries only the command's output (a gzip stream for export-seed); logs go to stderr."""
    import logging
    from datetime import datetime, timezone

    from backend.tutor.db import make_engine, migrate, session_scope
    from backend.tutor.demo import seed, state

    logging.basicConfig(stream=sys.stderr)
    cmd = args.demo_command
    if cmd == "start" and not settings.demo_mode:
        print("demo start needs DEMO_MODE=true", file=sys.stderr)
        sys.exit(2)
    if cmd == "start":
        from backend.core import config
        from backend.core.cost import has_price

        if not has_price(config.HAIKU_MODEL):  # metering would fail closed on the first model call
            print(f"demo start: the Haiku model {config.HAIKU_MODEL!r} (FOUNDRY_HAIKU_DEPLOYMENT) has no price; "
                  "add it to PRICE_TABLE_JSON or use a priced model name", file=sys.stderr)
            sys.exit(2)
    if cmd != "export-seed":  # the export is read-only on the source: no migration, no DDL
        migrate(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        if cmd in ("export-seed", "import-seed"):
            from backend.tutor.ingest.embed import make_embedder
            from backend.tutor.ingest.index import make_index

            index = make_index(settings, make_embedder(settings))
            try:
                if cmd == "export-seed":
                    counts = seed.export_seed(engine, index, args.slug, sys.stdout.buffer,
                                              embedder=settings.embedder, exclude_urls=args.exclude_url)
                else:
                    counts = seed.import_seed(engine, index, sys.stdin.buffer, embedder=settings.embedder)
            except seed.SeedRefused as e:
                print(str(e), file=sys.stderr)
                sys.exit(2)
            sys.stdout.buffer.flush()
            print(f"{cmd}: {json.dumps(counts)}", file=sys.stderr)
        elif cmd == "start":
            now = datetime.now(timezone.utc)
            with session_scope(engine) as s:
                ticket = state.start(s, budget_usd=args.budget, minutes=args.minutes,
                                     signin_minutes=args.signin_minutes, seed_slug=args.seed_slug, now=now)
                deadline = state.status(s, now)["signin_deadline"]
            print(json.dumps({"ticket": ticket, "signin_deadline": deadline}))
        else:
            from backend.tutor.models import DemoState

            with session_scope(engine) as s:
                out = state.status(s, datetime.now(timezone.utc))
                row = s.get(DemoState, 1)
                out["roadmaps"] = seed.visitor_roadmaps(s, row.seed_slug if row else None)
            print(json.dumps(out))
    finally:
        engine.dispose()


def _import_sde(args, settings) -> None:
    from backend.tutor.db import make_engine, migrate
    from backend.tutor.ingest.embed import make_embedder
    from backend.tutor.ingest.import_sde import import_sde
    from backend.tutor.ingest.index import make_index

    migrate(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        out = import_sde(engine, make_index(settings, make_embedder(settings)), limit=args.limit)
        print(json.dumps(out, indent=2))
    finally:
        engine.dispose()


def _protect_stdout():
    """For stdio MCP: stdout must carry the protocol only. Keep the real stdout as a private stream for the
    protocol, send everything else that would reach it (print(), logging, C extensions, child processes, which
    inherit fd 1) to stderr, and return the protocol stream."""
    import logging

    sys.stdout.flush()
    protocol = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    return protocol


def _mcp(args, settings, protocol) -> None:
    """Serve one own MCP server on stdio, with the API's dependencies (migrated database, engine, net, index,
    embedder). `ingestion` also runs the job workers (and the settle hook) unless --no-workers, with a gateway
    (`build_gateway`, as the API's workers have; stopped on exit) so they render `needs_browser` pages too."""
    from backend.tutor.db import make_engine, migrate
    from backend.tutor.ingest.embed import make_embedder
    from backend.tutor.ingest import feed
    from backend.tutor.ingest.handlers import HANDLERS, settled_hook
    from backend.tutor.ingest.index import make_index
    from backend.tutor.ingest.net import make_net
    from backend.tutor.jobs.worker import JobContext, WorkerPool
    from backend.tutor.mcp.build import build_gateway, build_own_server
    from backend.tutor.telemetry import setup_tracing

    migrate(settings.database_url)
    engine = make_engine(settings.database_url)
    pool = provider = gateway = None
    try:
        net = make_net(settings, engine)
        embedder = make_embedder(settings)
        index = make_index(settings, embedder)
        on_settled = settled_hook(engine, settings)
        server = build_own_server(args.server, engine, net, index, embedder, settings, on_settled)
        if args.server == "ingestion" and not args.no_workers and settings.ingest_workers > 0:
            provider = setup_tracing(settings.otel_endpoint)
            gateway = build_gateway(engine, net, index, embedder, settings, on_settled)
            gateway.start()  # a loop thread only: no server is contacted before its first use
            ctx = JobContext(engine=engine, net=net, settings=settings, index=index, gateway=gateway)
            pool = WorkerPool(ctx, HANDLERS, settings.ingest_workers, on_settled=on_settled,
                              tracer_provider=provider, on_job=feed.job_hook)
            pool.start()
        sys.stdout = protocol  # the MCP stdio transport writes to sys.stdout
        try:
            server.run(transport="stdio", show_banner=False)
        finally:
            sys.stdout = sys.stderr
    finally:
        if pool is not None:
            pool.stop()
        if gateway is not None:
            gateway.stop()
        if provider is not None:
            provider.shutdown()
        engine.dispose()


def _overrides_engine(settings, registry):
    """An engine for the on/off overrides (read only: no migration), or None (registry defaults) when they cannot
    be read."""
    from backend.tutor.db import make_engine
    from backend.tutor.mcp.registry import effective_enabled

    engine = make_engine(settings.database_url)
    try:
        for spec in registry.servers[:1]:
            effective_enabled(engine, spec)
        return engine
    except Exception as e:  # unreachable, or not migrated yet
        print(f"mcp-check: database unavailable ({type(e).__name__}); using the registry defaults",
              file=sys.stderr)
        engine.dispose()
        return None


def _mcp_check(args, settings) -> None:
    """Build the API's registry and gateway (own servers in-process; no workers, no HTTP), refresh every server's
    health and print it. A report, not a gate: it always returns (exit 0). Health errors are already scrubbed."""
    import asyncio
    from dataclasses import asdict

    from backend.core.redact import redact
    from backend.tutor.ingest.embed import make_embedder
    from backend.tutor.ingest.index import make_index
    from backend.tutor.ingest.net import make_net
    from backend.tutor.mcp.build import build_own_servers
    from backend.tutor.mcp.gateway import Gateway
    from backend.tutor.mcp.registry import RegistryError, load_registry

    try:
        registry = load_registry(settings.mcp_registry, os.environ)
    except RegistryError as e:
        print(f"mcp-check: {redact(str(e))}", file=sys.stderr)
        return
    engine = _overrides_engine(settings, registry)
    try:
        embedder = make_embedder(settings)
        inproc = build_own_servers(engine, make_net(settings, engine), make_index(settings, embedder), embedder,
                                   settings, None)
        gateway = Gateway(registry, engine=engine, inproc=inproc, env=os.environ)
        gateway.start()
        try:
            health = asyncio.run(gateway.health(refresh=True))
        finally:
            gateway.stop()
    finally:
        if engine is not None:
            engine.dispose()
    if args.json:
        print(json.dumps([asdict(h) for h in health], indent=2))
        return
    rows = [("name", "state", "tools", "latency_ms", "error")]
    rows += [(h.name, h.state, str(h.tools), "-" if h.latency_ms is None else str(h.latency_ms),
              " ".join((h.error or "-").split())) for h in health]
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[4])


def main(argv: list[str] | None = None) -> None:
    from backend.tutor.mcp import OWN_SERVERS
    from backend.tutor.settings import load_settings

    parser = argparse.ArgumentParser(prog="python -m backend.tutor", description="Run the roadmap tutor API.")
    parser.add_argument(
        "--create-db",
        action="store_true",
        help="create the database named in DATABASE_URL if it does not exist, then start",
    )
    sub = parser.add_subparsers(dest="command")
    ingest = sub.add_parser("ingest", help="run the ingestion workers for one roadmap in the foreground")
    ingest.add_argument("slug")
    ingest.add_argument("--until-idle", action="store_true",
                        help="run inline and stop once no job is due (instead of waiting for a final status)")
    sub.add_parser("recheck", help="re-check every resource URL of a roadmap").add_argument("slug")
    imp = sub.add_parser("import-sde", help="import the demo SDE knowledge base as the roadmap sde-mastery")
    imp.add_argument("--limit", type=int, help="import only the first N documents")
    sub.add_parser("report", help="print a roadmap's ingestion report as JSON").add_argument("slug")
    mcp = sub.add_parser("mcp", help="serve one own MCP server on stdio (for Claude Desktop / Claude Code)")
    mcp.add_argument("server", choices=OWN_SERVERS)
    mcp.add_argument("--no-workers", action="store_true",
                     help="ingestion only: do not run the job workers in this process")
    check = sub.add_parser("mcp-check", help="connect to every registry server and print its health (always exit 0)")
    check.add_argument("--json", action="store_true", help="print a JSON list instead of one line per server")
    demo = sub.add_parser("demo", help="live-demo seed and state commands")
    dsub = demo.add_subparsers(dest="demo_command", required=True)
    exp = dsub.add_parser("export-seed", help="write a roadmap's seed (gzip JSON lines) to stdout")
    exp.add_argument("--slug", required=True)
    exp.add_argument("--exclude-url", action="append", default=[], metavar="PREFIX",
                     help="drop documents whose URL starts with PREFIX (repeatable)")
    dsub.add_parser("import-seed", help="read a seed from stdin into an empty database and Qdrant")
    dstart = dsub.add_parser("start", help="begin a demo and print its sign-in ticket as JSON")
    dstart.add_argument("--budget", type=float, required=True, metavar="USD")
    dstart.add_argument("--minutes", type=int, default=45)
    dstart.add_argument("--signin-minutes", type=int, default=10)
    dstart.add_argument("--seed-slug", required=True)
    dsub.add_parser("status", help="print the demo state and the visitor's roadmaps as JSON")
    args = parser.parse_args(argv)
    protocol = _protect_stdout() if args.command == "mcp" else None
    settings = load_settings()
    settings.validate()
    if args.create_db:
        from backend.tutor.db import create_database_if_missing

        create_database_if_missing(settings.database_url)
    if args.command == "demo":
        _demo(args, settings)
        return
    if args.command == "import-sde":
        _import_sde(args, settings)
        return
    if args.command == "mcp":
        _mcp(args, settings, protocol)
        return
    if args.command == "mcp-check":
        _mcp_check(args, settings)
        return
    if args.command:
        _command(args, settings)
        return
    import uvicorn

    # An MCP client (Claude Code, Desktop) keeps a stream open on /mcp/<name>/; without a bound, uvicorn would wait
    # for it forever on Ctrl-C before running the lifespan shutdown.
    uvicorn.run(build_app(settings), host=settings.host, port=settings.port, timeout_graceful_shutdown=5)


def build_app(settings):
    """The served app: migrated database, ingestion handlers and the settle hook (finalize the roadmap).
    The engine lives as long as the process (`app.state.engine`)."""
    from backend.tutor.api import create_app
    from backend.tutor.db import make_engine, migrate
    from backend.tutor.ingest.handlers import HANDLERS, settled_hook

    migrate(settings.database_url)
    engine = make_engine(settings.database_url)
    return create_app(settings, engine=engine, handlers=HANDLERS, on_settled=settled_hook(engine, settings))


if __name__ == "__main__":
    main()

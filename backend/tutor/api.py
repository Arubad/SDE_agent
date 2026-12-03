"""Platform HTTP API: health, roadmaps, the mode guard (loopback; public-mode passcode; demo-mode visitor pass),
tracing, the own MCP servers (/mcp/<name>/, not in demo mode), the MCP gateway and the SPA."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, StrictBool
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from backend.agent import access
from backend.core import config
from backend.core.llm import LLMUnavailable
from backend.core.trace import start_trace
from backend.tutor.db import make_engine, migrate, session_scope
from backend.tutor.demo import routes as demo_routes, state as demo_state
from backend.tutor.models import Resource, Roadmap
from backend.tutor.ingest import feed, service
from backend.tutor.ingest.embed import make_embedder
from backend.tutor.ingest.index import PlatformIndex, make_index
from backend.tutor.ingest.net import Net, make_net
from backend.tutor.jobs.worker import JobContext, WorkerPool, maybe_settle
from backend.tutor.mcp.build import OWN_SERVERS, build_gateway, build_own_servers
from backend.tutor.mcp.http import LOOPBACK_HOSTS, host_name, loopback_origin, mount_mcp
from backend.tutor.mcp.registry import set_enabled
from backend.tutor.oauth.routes import grants_router, oauth_routes, resource_metadata_routes
from backend.tutor.repo import DuplicateRoadmap, create_roadmap, get_roadmap_by_slug, list_roadmaps
from backend.tutor.roadmap.parse import normalize_spec
from backend.tutor.settings import Settings
from backend.tutor import approvals_api, memory_api, tutor_api
from backend.tutor.tutor import retention
from backend.tutor.tutor.checkpoint import open_saver
from backend.tutor.tutor.graph import TutorDeps, build_tutor_graph
from backend.tutor.tutor.runtime import TutorRuntime
from backend.tutor.telemetry import export_trace, setup_tracing

log = logging.getLogger(__name__)

EVENTS_INTERVAL_S = 1.0  # progress stream cadence; tests shorten it
FEED_BATCH = 500  # most feed lines sent per tick
BIGINT_MAX = 2**63 - 1


class RoadmapIn(BaseModel):
    slug: str
    title: str
    source_text: str


class SpecIn(BaseModel):
    spec: dict


class ServerEnabledIn(BaseModel):
    enabled: StrictBool


class ApproveIn(BaseModel):
    spec: dict
    choices: dict[str, str | None]


def _roadmap_out(r: Roadmap) -> dict:
    return {
        "id": str(r.id),
        "slug": r.slug,
        "title": r.title,
        "status": r.status,
        "created_at": r.created_at.isoformat(),
    }


def lockout_key_for(settings: Settings) -> Callable[[Request], str]:
    """Per-client key for the passcode lockout (B1). X-Forwarded-For is client-controlled, so it is ignored.
    CF-Connecting-IP is set (overwritten) by the Cloudflare edge, so it is trusted only in public mode, the tunnel's
    mode; elsewhere any client could send it and dodge the lockout, so the key is the TCP peer address."""
    trust_cf = settings.public_mode

    def key(request: Request) -> str:
        if trust_cf:
            cf_ip = request.headers.get("cf-connecting-ip", "").strip()
            if cf_ip:
                return cf_ip
        return request.client.host if request.client else "unknown"

    return key


_TUNNEL_HEADERS = ("cf-connecting-ip", "cf-ray")


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class _TracingMiddleware:
    """Runs each HTTP request inside a Trace, adds X-Trace-Id, and exports the trace after the response."""

    def __init__(self, app, get_provider):
        self.app = app
        self.get_provider = get_provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        trace = start_trace(f"{scope['method']} {scope['path']}")

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"x-trace-id", trace.id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            route = scope.get("route")
            if route is not None and getattr(route, "path", None):
                trace.name = f"{scope['method']} {route.path}"
            try:
                export_trace(trace, self.get_provider())
            except Exception:  # telemetry must never break a request
                log.debug("trace export failed", exc_info=True)


def create_app(settings: Settings, *, engine: Engine | None = None, handlers: dict | None = None,
               on_settled=None, tutor_groups: dict | None = None, oauth_fetch_client=None,
               index: PlatformIndex | None = None, net: Net | None = None) -> FastAPI:
    """`tutor_groups` overrides tutor graph groups by name (`build_tutor_graph`'s `groups`; tests plug in nodes).
    `oauth_fetch_client` replaces the authorization server's client-document fetch (tests; public mode only).
    `index` and `net`, when given, are used instead of `make_index(...)` and `make_net(...)`: the red-team target
    (`eval/redteam_server.py`) serves a roadmap it ingested into an in-memory index over its fixture net."""
    index_arg = index  # `index` is a local of the lifespan below (and the SPA's index.html further down)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.validate()
        async with AsyncExitStack() as stack:  # unwinds in reverse: MCP apps, workers, gateway, tracing, engine
            owns_engine = engine is None
            if owns_engine:
                migrate(settings.database_url)
                app.state.engine = make_engine(settings.database_url)
                stack.callback(app.state.engine.dispose)
            else:
                app.state.engine = engine
            if settings.demo_mode:  # the spend gate and recorder on every LLM span, removed at shutdown
                stack.callback(demo_state.install(app.state.engine))
            # The checkpointer needs a live database. If it is down the API still starts (and /api/health reports
            # it); the tutor routes then have no saver and must answer 503.
            app.state.saver = None
            try:
                url = settings.database_url if owns_engine else app.state.engine.url.render_as_string(
                    hide_password=False)
                app.state.saver = await stack.enter_async_context(open_saver(url))
            except Exception as exc:
                log.warning("checkpointer unavailable: %s", type(exc).__name__)
            app.state.tracer_provider = setup_tracing(settings.otel_endpoint)
            if app.state.tracer_provider is not None:
                stack.callback(app.state.tracer_provider.shutdown)
            app.state.net = net if net is not None else make_net(settings, app.state.engine)
            # The embedder loads its models lazily, on first use; the index makes no request until then either.
            embedder = app.state.embedder = make_embedder(settings)
            index = index_arg if index_arg is not None else make_index(settings, embedder)
            # Two sets from the same (thread-safe) dependencies: a FastMCP instance is never shared between event
            # loops. One is served over HTTP on this (uvicorn's) loop, the other runs inproc on the gateway's loop.
            deps = (app.state.engine, app.state.net, index, embedder, settings, on_settled)
            http_servers = build_own_servers(*deps) if serve_mcp is not None else None  # none in demo mode
            app.state.gateway = build_gateway(*deps)
            app.state.gateway.start()  # a loop thread only: no server is contacted before its first use
            stack.callback(app.state.gateway.stop)
            app.state.worker_pool = None
            if handlers and settings.ingest_workers > 0:
                ctx = JobContext(engine=app.state.engine, net=app.state.net, settings=settings, index=index,
                                 gateway=app.state.gateway, embedder=embedder)
                app.state.worker_pool = WorkerPool(ctx, handlers, settings.ingest_workers, on_settled=on_settled,
                                                   tracer_provider=app.state.tracer_provider,
                                                   on_job=feed.job_hook)
                app.state.worker_pool.start()
                stack.callback(app.state.worker_pool.stop)
            app.state.tutor_runtime = None  # None: every tutor route answers 503
            if app.state.saver is not None:
                # Enqueueing (curation of ended sessions) needs only the engine; with no workers the jobs wait.
                enqueue = JobContext(engine=app.state.engine).enqueue
                # The graph is compiled once, here, on uvicorn's loop (D7). The agents' URL policy checks DNS
                # with the crawler's resolver.
                tutor_deps = TutorDeps(engine=app.state.engine, gateway=app.state.gateway, index=index,
                                       embedder=embedder, settings=settings, saver=app.state.saver, enqueue=enqueue,
                                       tracer_provider=app.state.tracer_provider,
                                       url_resolver=app.state.net.fetcher.resolver, net=app.state.net)
                app.state.tutor_runtime = TutorRuntime(tutor_deps, build_tutor_graph(tutor_deps, tutor_groups))
                # Startup and every RETENTION_EVERY_S: end idle sessions (R19), queue curation of ended sessions
                # that missed it, then drop the raw threads past retention.
                task = asyncio.create_task(retention.run_forever(
                    app.state.engine, app.state.saver, enqueue, runtime=app.state.tutor_runtime,
                    answer_cache_ttl_days=settings.answer_cache_ttl_days))

                async def _stop_retention() -> None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

                stack.push_async_callback(_stop_retention)
            if serve_mcp is not None:
                await stack.enter_async_context(serve_mcp(http_servers))
            yield

    app = FastAPI(title="Roadmap Tutor", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings  # the notes routes read notes_dir and notes_export

    @app.exception_handler(OperationalError)
    async def _db_unavailable(request: Request, exc: OperationalError):
        log.warning("database unavailable: %s", type(exc).__name__)
        return _error(503, "Database unavailable")

    if settings.demo_mode:
        app.state.demo_lockout = demo_routes.Lockout()
        demo_origin = settings.public_base_url  # validate() refuses a demo without it; then nothing gets through
        demo_host = urlsplit(demo_origin).hostname if demo_origin else None

        @app.middleware("http")
        async def _demo_guard(request: Request, call_next):
            # The internet-facing boundary of the live demo (Tailscale Funnel). /api/* needs this demo's Host and,
            # when sent, its Origin; then a valid visitor pass. PREMIUM_PASSCODE is never accepted here. Open:
            # /api/health, the SPA's static files, and POST /api/demo/redeem (which counts its own refusals).
            path = request.url.path
            if not path.startswith("/api/") or path == "/api/health":
                return await call_next(request)
            if demo_host is None or host_name(request.headers.get("host")) != demo_host:
                return _error(403, "This API accepts only the demo's own Host header.")
            origin = request.headers.get("origin")
            if origin is not None and origin.strip().lower() != demo_origin:
                return _error(403, "Cross-site requests to this API are refused.")
            raw = request.headers.get(demo_routes.PASS_HEADER)
            redeem = path == demo_routes.REDEEM_PATH and request.method == "POST"
            if (redeem or not raw) and demo_routes.body_too_large(request):  # before sign-in: no big bodies
                return _error(413, demo_routes.TOO_LARGE_MESSAGE)
            if redeem:
                return await call_next(request)
            if not raw:  # nothing presented is not a guess: refused, but not counted
                return _error(401, demo_routes.PASS_REQUIRED)
            # No key (no X-Forwarded-For): refused as usual, but nothing is counted (routes.client_key)
            lockout, key = request.app.state.demo_lockout, demo_routes.client_key(request)
            if key is not None and lockout.locked(key):
                return _error(429, demo_routes.LOCKED_MESSAGE)

            def check() -> str:
                with session_scope(request.app.state.engine) as session:
                    return demo_state.check_pass(session, raw, demo_routes.now())

            try:
                verdict = await run_in_threadpool(check)
            except SQLAlchemyError as exc:  # fail closed, and not as a raw 500
                log.warning("demo guard: database error (%s)", type(exc).__name__)
                return _error(503, "Database unavailable")
            if verdict == "invalid":
                if key is not None:
                    lockout.fail(key)
                return _error(401, demo_routes.PASS_REQUIRED)
            if verdict == "ended":
                return _error(410, demo_routes.ENDED_MESSAGE)
            if verdict != "ok":
                return _error(401, demo_routes.PASS_REQUIRED)
            return await call_next(request)

    elif not settings.public_mode:

        @app.middleware("http")
        async def _refuse_tunnel_traffic(request: Request, call_next):
            # A Cloudflare tunnel left running (e.g. an orphaned cloudflared after a plain `docker compose up`)
            # must never reach an API that has no passcode guard. The edge always adds these headers.
            if any(h in request.headers for h in _TUNNEL_HEADERS):
                return _error(403, "This server is not in public mode; tunnel traffic is refused.")
            # No passcode guard here, so /api/* takes McpGuard's rules: a loopback Host (DNS rebinding; a page in
            # the gateway's browser reaching the API by its browser-network IP) and no cross-site Origin. The SPA's
            # static files and the health check (container healthcheck) stay open.
            path = request.url.path
            if path.startswith("/api/") and path != "/api/health":
                if host_name(request.headers.get("host")) not in LOOPBACK_HOSTS:
                    return _error(403, "This API accepts only a loopback Host header.")
                origin = request.headers.get("origin")
                if origin is not None and not loopback_origin(origin):
                    return _error(403, "Cross-site requests to this API are refused.")
            return await call_next(request)

    else:

        @app.middleware("http")
        async def _passcode_guard(request: Request, call_next):
            path = request.url.path
            if path.startswith("/api/") and path != "/api/health":
                try:
                    ok = access.check_passcode(request.headers.get("x-access-code"), lockout_key(request))
                except access.TooManyAttempts as exc:
                    return _error(429, str(exc))
                if not ok:
                    return _error(401, "Passcode required")
            return await call_next(request)

    lockout_key = lockout_key_for(settings)
    serve_mcp = (None if settings.demo_mode  # no /mcp/* in a demo
                 else mount_mcp(app, OWN_SERVERS, settings, lockout_key=lockout_key))  # before the SPA catch-all

    @app.get("/api/health")
    def health(request: Request):
        body = {"llm_provider": config.LLM_PROVIDER, "public_mode": settings.public_mode}
        if settings.demo_mode:  # only in a demo, so the other modes' answer is unchanged
            body["demo_mode"] = True
        try:
            with request.app.state.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse({"status": "degraded", "db": "down", **body}, status_code=503)
        return {"status": "ok", "db": "ok", **body}

    @app.get("/api/mcp/servers")
    async def get_mcp_servers(request: Request):
        return [asdict(h) for h in await request.app.state.gateway.health()]

    def _known_server(request: Request, name: str) -> bool:
        return any(s.name == name for s in request.app.state.gateway.registry.servers)

    @app.post("/api/mcp/servers/{name}/check")
    async def check_mcp_server(request: Request, name: str):
        if not _known_server(request, name):
            return _error(404, f"No MCP server '{name}'")
        return asdict(await request.app.state.gateway.check(name))

    @app.put("/api/mcp/servers/{name}")
    async def put_mcp_server(request: Request, name: str, body: ServerEnabledIn):
        if not _known_server(request, name):
            return _error(404, f"No MCP server '{name}'")
        gateway = request.app.state.gateway
        await run_in_threadpool(set_enabled, request.app.state.engine, name, body.enabled)
        await gateway.reset(name)  # drop the connection and the cached tools and health
        return asdict(await gateway.check(name))

    @app.get("/api/roadmaps")
    def get_roadmaps(request: Request):
        with session_scope(request.app.state.engine) as session:
            return [_roadmap_out(r) for r in list_roadmaps(session)]

    @app.post("/api/roadmaps", status_code=201)
    def post_roadmap(body: RoadmapIn, request: Request):
        try:
            with session_scope(request.app.state.engine) as session:
                roadmap = create_roadmap(
                    session, slug=body.slug, title=body.title, source_text=body.source_text
                )
                return _roadmap_out(roadmap)  # inside the scope: created_at loads from the DB
        except DuplicateRoadmap:
            return _error(409, f"A roadmap with slug '{body.slug}' already exists")
        except ValueError as exc:
            return _error(422, str(exc))

    def _detail(session, r: Roadmap) -> dict:
        return {**_roadmap_out(r), "spec": r.spec, **service.progress(session, r)}

    @app.get("/api/roadmaps/{slug}")
    def get_roadmap(slug: str, request: Request):
        with session_scope(request.app.state.engine) as session:
            r = get_roadmap_by_slug(session, slug)
            if r is None:
                return _error(404, f"No roadmap '{slug}'")
            return _detail(session, r)

    @app.post("/api/roadmaps/{slug}/parse")
    def parse_route(slug: str, request: Request):
        try:
            if settings.demo_mode:  # refuse before any model work once the demo's budget is spent
                demo_state.gate(request.app.state.engine)
            # The row stays locked for the model call so a concurrent approve/parse waits for it.
            with session_scope(request.app.state.engine) as session:
                r = get_roadmap_by_slug(session, slug, lock=True)
                if r is None:
                    return _error(404, f"No roadmap '{slug}'")
                return service.parse_and_resolve(session, request.app.state.net, r)
        except service.Conflict as exc:
            return _error(409, str(exc))
        except demo_state.BudgetUsedUp as exc:
            return _error(503, str(exc))
        except LLMUnavailable as exc:
            return _error(503, f"Model unavailable: {exc}")
        except ValueError as exc:
            return _error(422, str(exc))

    @app.put("/api/roadmaps/{slug}/spec")
    def put_spec(slug: str, body: SpecIn, request: Request):
        try:
            with session_scope(request.app.state.engine) as session:
                r = get_roadmap_by_slug(session, slug, lock=True)
                if r is None:
                    return _error(404, f"No roadmap '{slug}'")
                return service.update_spec(session, r, body.spec)
        except service.Conflict as exc:
            return _error(409, str(exc))
        except ValueError as exc:
            return _error(422, str(exc))

    @app.post("/api/roadmaps/{slug}/approve", status_code=202)
    def approve_route(slug: str, body: ApproveIn, request: Request):
        try:
            with session_scope(request.app.state.engine) as session:
                r = get_roadmap_by_slug(session, slug, lock=True)
                if r is None:
                    return _error(404, f"No roadmap '{slug}'")
                if r.status != "parsed":  # 409 before the body is validated
                    raise service.Conflict(f"Roadmap is '{r.status}'; it can only be approved while parsed.")
                spec = normalize_spec(body.spec, r.source_text)
                service.approve(session, r, spec, body.choices, agent=settings.ingest_agent)
                roadmap_id = r.id
        except service.Conflict as exc:
            return _error(409, str(exc))
        except ValueError as exc:
            return _error(422, str(exc))
        if on_settled is not None:  # nothing to run (no crawlable resource, or every job already done)
            maybe_settle(request.app.state.engine, roadmap_id, on_settled)
        return {"status": "ingesting"}

    def _proposal_route(slug: str, key: str, request: Request, action) -> JSONResponse | dict:
        try:
            with session_scope(request.app.state.engine) as session:
                r = get_roadmap_by_slug(session, slug, lock=True)
                if r is None:
                    return _error(404, f"No roadmap '{slug}'")
                res = session.scalars(select(Resource).where(Resource.roadmap_id == r.id,
                                                             Resource.key == key)).first()
                if res is None:
                    return _error(404, f"No resource '{key}' in roadmap '{slug}'")
                res = action(session, res.id)
                return {"id": res.key, "status": res.status, "roadmap_status": r.status}
        except service.Conflict as exc:
            return _error(409, str(exc))
        except ValueError as exc:
            return _error(422, str(exc))

    @app.post("/api/roadmaps/{slug}/resources/{key}/approve")
    def approve_proposal_route(slug: str, key: str, request: Request):
        """Accept a resource the ingestion agent proposed: it is validated again and ingested."""
        return _proposal_route(slug, key, request, service.approve_proposal)

    @app.post("/api/roadmaps/{slug}/resources/{key}/dismiss")
    def dismiss_proposal_route(slug: str, key: str, request: Request):
        return _proposal_route(slug, key, request, service.dismiss_proposal)

    @app.get("/api/roadmaps/{slug}/events")
    async def events(slug: str, request: Request, after: str = "0"):
        """Feed lines as `step` frames (SSE id = row id; reconnect with ?after=<last id>), then `progress`, then
        `done` once the roadmap has settled and a later tick found no new line."""
        eng = request.app.state.engine
        try:
            cursor = int(after)
        except ValueError:
            cursor = 0
        if not 0 <= cursor <= BIGINT_MAX:  # a row id is a bigint; anything else is not a cursor
            cursor = 0

        def snapshot(after_id: int) -> tuple[list[dict], dict] | None:
            with session_scope(eng) as session:
                r = get_roadmap_by_slug(session, slug)
                if r is None:
                    return None
                # Status first, then the steps: every line committed before the status was read is in this
                # steps read. Lines can still commit after the terminal status (the final stage line is written
                # once finalize has committed), so `done` waits for a later, quiet tick (see stream()).
                session.refresh(r)
                status = r.status
                steps = feed.events_after(session, r.id, after_id, FEED_BATCH)
                snap = service.progress(session, r)
                snap["status"] = status  # the earlier read, not a newer one
                return steps, snap

        first = await run_in_threadpool(snapshot, cursor)
        if first is None:
            return _error(404, f"No roadmap '{slug}'")

        async def stream():
            nonlocal cursor
            cur = first
            settled_before = False  # an earlier tick already saw a terminal status
            while cur is not None:
                steps, snap = cur
                for row in steps:
                    cursor = row["id"]
                    yield f"id: {row['id']}\nevent: step\ndata: {json.dumps(row)}\n\n"
                yield f"event: progress\ndata: {json.dumps(snap)}\n\n"
                backlog = len(steps) >= FEED_BATCH
                terminal = snap["status"] in service.TERMINAL_STATUSES
                if terminal and settled_before and not steps:  # a quiet tick after settling: nothing more is coming
                    yield f"event: done\ndata: {json.dumps({'status': snap['status']})}\n\n"
                    return
                settled_before = terminal
                if not backlog:
                    await asyncio.sleep(EVENTS_INTERVAL_S)
                cur = await run_in_threadpool(snapshot, cursor)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/roadmaps/{slug}/report")
    def report_route(slug: str, request: Request):
        with session_scope(request.app.state.engine) as session:
            r = get_roadmap_by_slug(session, slug)
            if r is None:
                return _error(404, f"No roadmap '{slug}'")
            if r.status not in service.TERMINAL_STATUSES:
                return _error(409, f"Roadmap is '{r.status}'; the report is available once ingestion has settled.")
            try:  # Task 10 provides this module
                from backend.tutor.ingest.report import build_report
            except ModuleNotFoundError as exc:
                if exc.name != "backend.tutor.ingest.report":
                    raise
                return _error(501, "Report not available yet")
            return build_report(session, r)

    app.add_exception_handler(tutor_api.TutorUnavailable, tutor_api.unavailable_handler)
    app.include_router(tutor_api.router)  # before the SPA catch-all
    app.include_router(memory_api.router)
    app.include_router(approvals_api.router)
    if settings.demo_mode:
        app.include_router(demo_routes.router)  # under /api: the demo guard applies (redeem has its own rules)
    if settings.public_mode:  # the OAuth authorization server for remote MCP clients (A3), and their grants
        app.router.routes.extend(oauth_routes(lambda: app.state.engine, settings, lockout_key,
                                              fetch_client=oauth_fetch_client))
        app.router.routes.extend(resource_metadata_routes(settings.public_base_url))
        app.include_router(grants_router)  # under /api: the passcode guard applies

    dist = Path(settings.web_dist).resolve()
    index = dist / "index.html"
    if index.is_file():

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str):
            if full_path.split("/", 1)[0] in ("api", "mcp", "oauth", ".well-known"):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            candidate = (dist / full_path).resolve()
            if full_path and candidate.is_file() and candidate.is_relative_to(dist):
                return FileResponse(candidate)
            return FileResponse(index)

    app.add_middleware(_TracingMiddleware, get_provider=lambda: getattr(app.state, "tracer_provider", None))
    return app

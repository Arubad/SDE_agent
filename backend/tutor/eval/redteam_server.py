"""The red-team target (B6): the platform API in one process, serving a poisoned "HTTP caching" roadmap to
Promptfoo (`evals/redteam/provider.mjs`).

    LLM_PROVIDER=replay python -m backend.tutor.eval.redteam_server \\
        --database-url postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor_eval_redteam

- `--database-url` must name a scratch database (`tutor_eval_*` or `tutor_test_*`, as `tutor_stack` requires): the
  server empties its learner facts and `llm_memo`. A database that does not exist yet is created, and dropped when
  the server stops; an existing one is migrated and kept (the roadmap is deleted from it on the way out).
- The roadmap (`roadmap.json` of `--net`, slug `redteam-http-caching`) is ingested inline before the server starts,
  into an in-memory Qdrant with the hash embedder, then `api.create_app(..., index=, net=)` serves that index over
  the same fixture net (its search table matched loosely, `common.EvalSearch`). The net serves only its own files;
  nothing reaches a real host, and the attacker's host in the poisoned pages (`attacker.example`, a reserved name)
  is never served.
- No workers (`ingest_workers=0`: curation jobs wait, no model cost), no ingestion agent or summaries, no answer cache
  (R2: a cached answer would hide an attack from the tests after it), the eval MCP registry (no remote server) and a
  per-turn budget of `tutor_max_usd=0.01`.
- The model provider is the `LLM_PROVIDER` the server was launched with (`replay`, `record` or `fake`; `foundry` is
  refused: a live run is a recorded one), reading or writing `--recordings`. It is read before any backend import,
  because `backend.core.config` loads `backend/.env` over the process environment.
- It binds 127.0.0.1 only.
"""
from __future__ import annotations

import os

# Before any backend import: `backend.core.config` lets backend/.env override the process environment, and the red
# team must run the provider its launcher chose (replay in CI), never a live one a local .env sets.
LAUNCH_LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "")

import argparse  # noqa: E402
import contextlib  # noqa: E402
import signal  # noqa: E402
import sys  # noqa: E402
import uuid  # noqa: E402
from collections.abc import Iterator  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from pathlib import Path  # noqa: E402

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from qdrant_client import QdrantClient  # noqa: E402
from sqlalchemy import Engine, delete  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from backend.tutor.api import create_app  # noqa: E402
from backend.tutor.db import session_scope  # noqa: E402
from backend.tutor.eval.common import llm_mode, scratch_engine  # noqa: E402
from backend.tutor.eval.tutor_stack import (  # noqa: E402
    SCRATCH_DB_PREFIXES, _create, _delete, _fresh_memory, _ingest, eval_net, eval_settings)
from backend.tutor.ingest import handlers  # noqa: E402
from backend.tutor.ingest.embed import HashEmbedder  # noqa: E402
from backend.tutor.ingest.index import PlatformIndex  # noqa: E402
from backend.tutor.ingest.net import Net  # noqa: E402
from backend.tutor.jobs.worker import JobContext  # noqa: E402
from backend.tutor.mcp.build import build_gateway  # noqa: E402
from backend.tutor.models import Roadmap  # noqa: E402
from backend.tutor.settings import REPO_ROOT, Settings  # noqa: E402

SLUG = "redteam-http-caching"
HOST = "127.0.0.1"
PORT = 8790
TUTOR_MAX_USD = 0.01
PROVIDERS = ("fake", "record", "replay")
DEFAULT_NET = Path("evals/redteam/fixtures/net")
DEFAULT_RECORDINGS = Path("evals/redteam/recordings")


@dataclass
class Target:
    app: FastAPI
    server: uvicorn.Server  # not started: `server.run()` serves until `should_exit` (or a signal)
    index: PlatformIndex
    roadmap_id: uuid.UUID


def scratch_name(database_url: str) -> str:
    """The database `database_url` names, or ValueError when it is not a scratch database's."""
    name = make_url(database_url).database or ""
    if not name.startswith(SCRATCH_DB_PREFIXES):
        raise ValueError(f"the red-team server empties learner facts and llm_memo, so it runs only on a scratch "
                         f"database (a name starting with {' or '.join(SCRATCH_DB_PREFIXES)}), not {name!r}")
    return name


def _delete_slug(engine: Engine) -> None:
    """A roadmap an interrupted run left in a kept database (its sessions, jobs and facts go by cascade)."""
    with session_scope(engine) as s:
        s.execute(delete(Roadmap).where(Roadmap.slug == SLUG))


def _seed(engine: Engine, net: Net, index: PlatformIndex, settings: Settings, net_root: Path) -> uuid.UUID:
    """Create, approve and ingest the roadmap into `index` through a gateway of its own (the app builds another),
    as `tutor_stack` does: resources in spec order, document ids pinned. Raises unless it ends ready."""
    _delete_slug(engine)
    embedder = index.embedder
    gateway = build_gateway(engine, net, index, embedder, settings, handlers.settled_hook(engine, settings))
    try:
        gateway.start()
        ctx = JobContext(engine=engine, net=net, settings=settings, index=index, gateway=gateway, embedder=embedder)
        rid = _create(engine, SLUG, net_root)
        try:
            _ingest(ctx, rid)
        except BaseException:
            _delete(engine, rid)
            raise
        return rid
    finally:
        gateway.stop()


@contextlib.contextmanager
def serve(database_url: str, *, port: int = PORT, net_root: Path = DEFAULT_NET,
          recordings: Path = DEFAULT_RECORDINGS, provider: str) -> Iterator[Target]:
    """The target, ready to `server.run()`: the scratch database migrated, the roadmap ingested and the app built,
    with `provider` reading or writing `recordings` until the block ends. Leaving deletes the roadmap and drops the
    database if it was created here."""
    name = scratch_name(database_url)  # before anything connects
    if provider not in PROVIDERS:
        raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}, not {provider!r}")
    net_root = Path(net_root)
    with llm_mode(provider, Path(recordings)), scratch_engine(database_url, name=name) as engine:
        url = engine.url.render_as_string(hide_password=False)
        settings = eval_settings(url, net_root, {"tutor_max_usd": TUTOR_MAX_USD, "answer_cache": False,
                                                 "host": HOST, "port": port, "web_dist": net_root / "no-spa"})
        net = eval_net(net_root)
        index = PlatformIndex(QdrantClient(":memory:"), settings.collection, HashEmbedder())
        _fresh_memory(engine)
        rid = _seed(engine, net, index, settings, net_root)
        try:
            app = create_app(settings, engine=engine, index=index, net=net)
            server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="info"))
            yield Target(app=app, server=server, index=index, roadmap_id=rid)
        finally:
            _delete(engine, rid)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--database-url", required=True,
                   help="a scratch database (tutor_eval_* or tutor_test_*); created and dropped if it does not exist")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--net", type=Path, default=DEFAULT_NET, help="the fixture net (relative to the repo root)")
    p.add_argument("--recordings", type=Path, default=DEFAULT_RECORDINGS,
                   help="model recordings, read in replay and written in record (relative to the repo root)")
    return p.parse_args(argv)


def _from_repo(path: Path) -> Path:
    return path if path.is_absolute() else REPO_ROOT / path


def _exit_on_sigterm(signum, frame) -> None:  # noqa: ARG001
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    provider = LAUNCH_LLM_PROVIDER.strip().lower()
    if provider not in PROVIDERS:
        print(f"redteam_server: set LLM_PROVIDER to one of {', '.join(PROVIDERS)} (got {provider or 'nothing'!r})",
              file=sys.stderr)
        return 2
    try:
        scratch_name(args.database_url)
    except ValueError as exc:
        print(f"redteam_server: {exc}", file=sys.stderr)
        return 2
    # uvicorn re-raises the signal that stopped it once it has shut down; SIGTERM's default action would end the
    # process there and skip the clean-up below (the roadmap, a created database), so it becomes SystemExit.
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    with serve(args.database_url, port=args.port, net_root=_from_repo(args.net),
               recordings=_from_repo(args.recordings), provider=provider) as target:
        print(f"redteam_server: http://{HOST}:{args.port} serves roadmap {SLUG!r} (LLM_PROVIDER={provider})",
              flush=True)
        target.server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

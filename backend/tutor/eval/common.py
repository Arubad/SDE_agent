"""Shared plumbing of the eval CLIs: a scratch database, provider switching (fake | record | replay | foundry), the
cost guard of live runs, result files and the dev/test split.

Every eval records live Haiku once (`record`, redacted recordings) and replays them for free afterwards (`replay`,
which never builds a Foundry client and raises `ReplayMiss` for a request it has no recording of)."""
from __future__ import annotations

import contextlib
import itertools
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from backend.core import config
from backend.tutor.db import make_engine
from backend.tutor.ingest import handlers
from backend.tutor.ingest.net import FixtureSearch, SearchResult

SPLITS = ("dev", "test")
SCRATCH_DB_PREFIX = "tutor_eval_"  # `scratch_engine`'s databases; the test suite's are `tutor_test_`


class CostGuardAbort(RuntimeError):
    """The projected cost of a live run passed the limit; the recordings written so far are kept."""


@contextlib.contextmanager
def deterministic_uuids():
    """Document ids reach the agent's prompt (`videos_without_transcript`); a counter makes a run's requests
    identical every time, which replay needs. Only the pipeline's own id hook is rebound: the global uuid.uuid4
    stays random because the Anthropic SDK draws from it per live request (replay does not), which would shift
    the counter between record and replay."""
    counter = itertools.count(1)
    real = handlers.new_document_id
    handlers.new_document_id = lambda: uuid.UUID(int=next(counter))
    try:
        yield
    finally:
        handlers.new_document_id = real


def projected_total(spent: float, configs_done: int, configs_total: int) -> float:
    """The whole run's cost if every config costs what the finished ones did on average."""
    return spent / configs_done * configs_total if configs_done else 0.0


@contextlib.contextmanager
def scratch_engine(database_url: str, *, name: str | None = None):
    """A migrated scratch database on the server `database_url` points at, dropped afterwards. With `name`, that
    database is used: created (and dropped afterwards) when it does not exist yet, else migrated and kept. The caller
    checks that `name` is a scratch database's."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from backend.tutor.db import migrate

    name = name or f"{SCRATCH_DB_PREFIX}{uuid.uuid4().hex[:8]}"
    admin_url = make_url(database_url).set(database="postgres")
    url = admin_url.set(database=name).render_as_string(hide_password=False)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine, created = None, False
    try:
        with admin.connect() as conn:
            if conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).first() is None:
                conn.execute(text(f'CREATE DATABASE "{name}"'))
                created = True
        migrate(url)
        engine = make_engine(url)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin.connect() as conn:
                conn.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :n "
                                  "AND pid <> pg_backend_pid()"), {"n": name})
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


class EvalSearch(FixtureSearch):
    """The fixture search table keyed `<category>:<query>`, matched loosely: the agent writes its own query, so the
    entry whose key shares the most words with it is returned (ties: the first key; no shared word: nothing)."""

    @staticmethod
    def _words(text: str) -> set[str]:
        return {w for w in "".join(c if c.isalnum() else " " for c in text.lower()).split() if len(w) > 2}

    def search(self, query: str, *, category: str = "general") -> list[SearchResult]:
        want = self._words(query)
        best, best_n = None, 0
        for key in sorted(self._table):
            cat, _, q = key.partition(":")
            n = len(want & self._words(q)) if cat == category else 0
            if n > best_n:
                best, best_n = key, n
        return [SearchResult(**r) for r in self._table[best]] if best else []


@contextlib.contextmanager
def llm_mode(provider: str, recordings_dir: Path) -> Iterator[None]:
    """Run the block with `config.LLM_PROVIDER = provider` reading or writing `recordings_dir`; both are restored
    afterwards, also on an error."""
    saved = (config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR)
    config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR = provider, str(recordings_dir)
    try:
        yield
    finally:
        config.LLM_PROVIDER, config.LLM_RECORDINGS_DIR = saved


def run_configs(configs: list[str], run: Callable[[str], dict], *, provider: str, max_projected_usd: float | None,
                log=print) -> dict[str, dict]:
    """`run(name)` for each config in order. In a live (`record`) run each result must carry `cost_usd` (a missing
    one raises KeyError: it would silently switch the guard off); with a limit, the projected total for all configs
    is checked after every config (and logged after the first), and `CostGuardAbort` is raised once it passes
    `max_projected_usd`. Other providers spend nothing and are not guarded (a missing cost counts as 0)."""
    results: dict[str, dict] = {}
    spent = 0.0
    for i, name in enumerate(configs, 1):
        results[name] = run(name)
        if provider == "record" and "cost_usd" not in results[name]:
            raise KeyError(f"config {name!r} returned no 'cost_usd'; a live run cannot be guarded without it")
        cost = float(results[name].get("cost_usd") or 0.0)
        spent += cost
        log(f"[{i}/{len(configs)}] {name}: cost ${cost:.4f} (total ${spent:.4f})")
        if max_projected_usd is not None and provider == "record":
            projected = projected_total(spent, i, len(configs))
            if i == 1:
                log(f"first config cost ${spent:.4f}; projected total ${projected:.4f} "
                    f"(limit ${max_projected_usd:.2f})")
            if projected > max_projected_usd:
                raise CostGuardAbort(f"projected total ${projected:.4f} exceeds ${max_projected_usd:.2f} "
                                     f"after {i} of {len(configs)} configs (spent ${spent:.4f}); aborting")
    return results


def write_results(name: str, split: str, result: dict, markdown: str, out_dir: Path) -> tuple[Path, Path]:
    """`<name>_<split>_<UTC timestamp>.json` (the full result) and `<name>_<split>_latest.md` (the report). A run
    that finishes in the same second as an earlier one gets `_2`, `_3`, ... after the timestamp instead of
    overwriting it; up to `_9` that name sorts after the earlier ones, so the newest result is still the last in name
    order."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    js, md = out_dir / f"{name}_{split}_{stamp}.json", out_dir / f"{name}_{split}_latest.md"
    n = 2
    while js.exists():
        js = out_dir / f"{name}_{split}_{stamp}_{n}.json"
        n += 1
    js.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    md.write_text(markdown, encoding="utf-8")
    return js, md


def split_filter(items: list[dict], split: str) -> list[dict]:
    """The items of one split (`dev` or `test`), or all of them (`all`), in their order. Every item must carry a
    `"split"` of `dev` or `test`; anything else is a data error (ValueError), as is an unknown `split`."""
    if split not in (*SPLITS, "all"):
        raise ValueError(f"split must be one of dev, test or all (got {split!r})")
    bad = [item.get("id", i) for i, item in enumerate(items) if item.get("split") not in SPLITS]
    if bad:
        raise ValueError(f"item(s) without a dev/test split: {bad}")
    return list(items) if split == "all" else [item for item in items if item["split"] == split]

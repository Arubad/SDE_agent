"""Platform settings, read from the environment (backend/.env is loaded by backend.core.config)."""
from __future__ import annotations

import importlib.util
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from backend.core import config

REPO_ROOT = Path(__file__).resolve().parents[2]
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}
TRANSCRIPT_ROUTES = ("captions", "ytdlp_cookies", "gemini", "whisper")
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3", "turbo")
EMBEDDERS = ("bge", "hash")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default="postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor", repr=False
    )
    qdrant_url: str = "http://127.0.0.1:6333"
    collection: str = "roadmap_chunks"
    public_mode: bool = False
    # DEMO_MODE: the live demo served over Tailscale Funnel. /api/* needs a visitor pass (backend/tutor/demo), not
    # PREMIUM_PASSCODE; no MCP endpoints and no OAuth. Needs PUBLIC_BASE_URL (the Funnel origin).
    demo_mode: bool = False
    # PUBLIC_BASE_URL: the public https:// origin (no path, no trailing `/`). Public mode builds the OAuth issuer and
    # the MCP resource URLs (`<base>/mcp/<name>`) from it.
    public_base_url: str | None = None
    otel_endpoint: str | None = None
    # PHOENIX_UI_URL: where the owner's browser reaches Phoenix (http://127.0.0.1:6006). Set, each chat turn's trace
    # links to its page there; never in demo mode. No trailing `/`.
    phoenix_ui_url: str | None = None
    web_dist: Path = REPO_ROOT / "web" / "dist"
    mcp_registry: Path = REPO_ROOT / "backend" / "tutor" / "mcp" / "servers.json"
    host: str = "127.0.0.1"
    port: int = 8000
    searxng_url: str | None = "http://127.0.0.1:8888"
    youtube_api_key: str | None = field(default=None, repr=False)
    transcript_routes: tuple[str, ...] = ("captions",)
    ytdlp_cookies_browser: str | None = None
    ingest_workers: int = 2  # 0 is valid: the API then starts no workers
    crawl_max_depth: int = 2
    crawl_max_pages: int = 50
    domain_interval_s: float = 1.0
    playlist_max_videos: int = 50
    net_fixtures_dir: Path | None = None
    embedder: str = "bge"  # "bge" or "hash"
    github_token: str | None = field(default=None, repr=False)  # GITHUB_TOKEN: GitHub API rate limits
    ingest_agent: bool = True  # INGEST_AGENT: the Haiku planner/recoverer around the job queue
    ingest_agent_budget_usd: float = 0.05  # per roadmap, all agent runs together
    ingest_agent_max_steps: int = 12
    ingest_agent_recovery_rounds: int = 2
    min_chunks_per_skill: int = 5  # a skill with fewer indexed chunks is a gap the recoverer looks at
    browser_render: bool = True  # BROWSER_RENDER: render `needs_browser` pages in the gateway's browser
    tutor_max_steps: int = 6  # model turns in one tutor tool loop
    tutor_max_tokens: int = 60_000  # input + output + cache writes + 0.1 x cache reads over one turn (R20)
    tutor_max_usd: float = 0.02  # per turn
    working_memory_tokens: int = 12_000  # the tutor's working-memory window
    ingest_summaries: bool = True  # INGEST_SUMMARIES: summarise sections after ingestion
    ingest_summary_budget_usd: float = 0.50  # per roadmap; past it summary jobs are skipped
    # NOTES_DIR: may be the learner's own Obsidian vault. Outside the repo on purpose: notes are the learner's data,
    # and a folder inside the repo could be committed by mistake. A relative NOTES_DIR resolves against the repo root.
    notes_dir: Path = Path.home() / "RoadmapTutor" / "notes"
    whisper_model: str = "base"  # WHISPER_MODEL: faster-whisper model for the opt-in "whisper" transcript route
    whisper_max_duration_s: int = 3600  # WHISPER_MAX_DURATION_S: longer videos are not downloaded or transcribed
    notes_export: bool = True  # NOTES_EXPORT: false stops every write to notes_dir (the zip download still works)
    answer_cache: bool = True  # ANSWER_CACHE: qa-mode first-turn answers reused for repeat questions (D12)
    answer_cache_ttl_days: int = 7  # ANSWER_CACHE_TTL_DAYS: cached answers older than this are expired

    def validate(self) -> None:
        if self.demo_mode:
            if self.public_mode:
                raise SettingsError("DEMO_MODE=true cannot be combined with PUBLIC_MODE=true")
            if not self.public_base_url:
                raise SettingsError("DEMO_MODE=true requires PUBLIC_BASE_URL (the Funnel origin, https://..., "
                                    "no path)")
            if self.notes_export:
                raise SettingsError("DEMO_MODE=true requires NOTES_EXPORT=false")
            if "gemini" in self.transcript_routes:
                raise SettingsError("DEMO_MODE=true refuses TRANSCRIPT_ROUTES containing gemini")
            # the owner's passcode and Google key never belong in a demo (only the demo env file reaches it)
            if config.PREMIUM_PASSCODE:
                raise SettingsError("DEMO_MODE=true refuses PREMIUM_PASSCODE: remove it from the demo env file")
            if config.GEMINI_API_KEY:
                raise SettingsError("DEMO_MODE=true refuses GEMINI_API_KEY: remove it from the demo env file")
        if self.public_mode and not config.PREMIUM_PASSCODE:
            raise SettingsError("PUBLIC_MODE=true requires PREMIUM_PASSCODE to be set")
        if self.public_mode and not self.public_base_url:
            raise SettingsError("PUBLIC_MODE=true requires PUBLIC_BASE_URL (https://your-host, no path)")
        if self.public_base_url is not None and not _is_https_origin(self.public_base_url):
            raise SettingsError("PUBLIC_BASE_URL must be an https:// origin with no path, query or login "
                                f"(got {self.public_base_url!r})")
        if "whisper" in self.transcript_routes and importlib.util.find_spec("faster_whisper") is None:
            raise SettingsError(
                "TRANSCRIPT_ROUTES=whisper needs faster-whisper: pip install -r requirements-whisper.txt, "
                "or build the image with INSTALL_WHISPER=true")


def _is_https_origin(url: str) -> bool:
    """`https://host[:port]` and nothing else: no path, query, fragment, login or whitespace."""
    if any(ch in url for ch in "?#@") or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and not parts.path


def _public_base_url(raw: str | None) -> str | None:
    """Trimmed, with any trailing `/` dropped and the scheme and host lowercased (the issuer and the resource URLs
    are compared as strings); empty means unset. `validate()` checks the shape."""
    value = (raw or "").strip().rstrip("/")
    scheme, sep, rest = value.partition("://")
    if sep:
        authority, slash, tail = rest.partition("/")
        value = f"{scheme.lower()}://{authority.lower()}{slash}{tail}"
    return value or None


def _notes_dir(raw: str) -> Path:
    """`~` expands; a relative path is relative to the repo root, not to whatever directory the server started in."""
    path = Path(raw.strip()).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def _parse_bool(name: str, raw: str | None) -> bool:
    value = (raw or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise SettingsError(f"{name} must be one of true/false, 1/0, yes/no or on/off (got {raw!r})")


def _parse_int(name: str, raw: str | None, default: int, minimum: int) -> int:
    if not (raw or "").strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(f"{name} must be an integer (got {raw!r})") from None
    if value < minimum:
        raise SettingsError(f"{name} must be >= {minimum} (got {value})")
    return value


def _parse_interval(name: str, raw: str | None, default: float) -> float:
    if not (raw or "").strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a number (got {raw!r})") from None
    if not math.isfinite(value) or value < 0:  # rejects inf and NaN too
        raise SettingsError(f"{name} must be a finite number >= 0 (got {raw!r})")
    return value


def _parse_usd(name: str, raw: str | None, default: float) -> float:
    if not (raw or "").strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a number (got {raw!r})") from None
    if not math.isfinite(value) or value < 0:
        raise SettingsError(f"{name} must be a finite number >= 0 (got {raw!r})")
    return value


def _parse_routes(raw: str | None, cookies_browser: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if not (raw or "").strip():
        return default
    routes = tuple(dict.fromkeys(r.strip() for r in raw.split(",") if r.strip()))
    unknown = [r for r in routes if r not in TRANSCRIPT_ROUTES]
    if unknown or not routes:
        raise SettingsError(f"TRANSCRIPT_ROUTES must be a comma list of {TRANSCRIPT_ROUTES} (got {raw!r})")
    if "ytdlp_cookies" in routes and not cookies_browser:
        raise SettingsError("TRANSCRIPT_ROUTES=ytdlp_cookies requires YTDLP_COOKIES_BROWSER to be set")
    return routes


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    d = Settings()
    whisper_model = (env.get("WHISPER_MODEL") or d.whisper_model).strip().lower()
    if whisper_model not in WHISPER_MODELS:
        raise SettingsError(f"WHISPER_MODEL must be one of {WHISPER_MODELS} (got {env.get('WHISPER_MODEL')!r})")
    embedder = (env.get("EMBEDDER") or d.embedder).strip().lower()
    if embedder not in EMBEDDERS:
        raise SettingsError(f"EMBEDDER must be one of {EMBEDDERS} (got {env.get('EMBEDDER')!r})")
    cookies_browser = (env.get("YTDLP_COOKIES_BROWSER") or "").strip() or None
    demo_mode = _parse_bool("DEMO_MODE", env.get("DEMO_MODE"))
    return Settings(
        database_url=env.get("DATABASE_URL") or d.database_url,
        qdrant_url=env.get("PLATFORM_QDRANT_URL") or d.qdrant_url,
        collection=env.get("PLATFORM_COLLECTION") or d.collection,
        public_mode=_parse_bool("PUBLIC_MODE", env.get("PUBLIC_MODE")),
        demo_mode=demo_mode,
        public_base_url=_public_base_url(env.get("PUBLIC_BASE_URL")),
        otel_endpoint=env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or None,
        phoenix_ui_url=(env.get("PHOENIX_UI_URL") or "").strip().rstrip("/") or None,
        web_dist=Path(env["WEB_DIST"]) if env.get("WEB_DIST") else d.web_dist,
        mcp_registry=Path(env["MCP_REGISTRY"]) if env.get("MCP_REGISTRY") else d.mcp_registry,
        host=env.get("HOST") or d.host,
        port=_parse_int("PORT", env.get("PORT"), d.port, 1),
        searxng_url=(env["SEARXNG_URL"].strip() or None) if "SEARXNG_URL" in env else d.searxng_url,
        youtube_api_key=env.get("YOUTUBE_API_KEY") or None,
        transcript_routes=_parse_routes(env.get("TRANSCRIPT_ROUTES"), cookies_browser, d.transcript_routes),
        ytdlp_cookies_browser=cookies_browser,
        ingest_workers=_parse_int("INGEST_WORKERS", env.get("INGEST_WORKERS"), d.ingest_workers, 0),
        crawl_max_depth=_parse_int("CRAWL_MAX_DEPTH", env.get("CRAWL_MAX_DEPTH"), d.crawl_max_depth, 0),
        crawl_max_pages=_parse_int("CRAWL_MAX_PAGES", env.get("CRAWL_MAX_PAGES"), d.crawl_max_pages, 1),
        domain_interval_s=_parse_interval(
            "DOMAIN_INTERVAL_S", env.get("DOMAIN_INTERVAL_S"), d.domain_interval_s
        ),
        playlist_max_videos=_parse_int(
            "PLAYLIST_MAX_VIDEOS", env.get("PLAYLIST_MAX_VIDEOS"), d.playlist_max_videos, 1
        ),
        net_fixtures_dir=Path(env["NET_FIXTURES_DIR"]) if env.get("NET_FIXTURES_DIR") else None,
        embedder=embedder,
        github_token=(env.get("GITHUB_TOKEN") or "").strip() or None,
        ingest_agent=(_parse_bool("INGEST_AGENT", env.get("INGEST_AGENT"))
                      if (env.get("INGEST_AGENT") or "").strip() else d.ingest_agent),
        browser_render=(_parse_bool("BROWSER_RENDER", env.get("BROWSER_RENDER"))
                        if (env.get("BROWSER_RENDER") or "").strip() else d.browser_render),
        tutor_max_steps=_parse_int("TUTOR_MAX_STEPS", env.get("TUTOR_MAX_STEPS"), d.tutor_max_steps, 1),
        tutor_max_tokens=_parse_int("TUTOR_MAX_TOKENS", env.get("TUTOR_MAX_TOKENS"), d.tutor_max_tokens, 1),
        tutor_max_usd=_parse_usd("TUTOR_MAX_USD", env.get("TUTOR_MAX_USD"), d.tutor_max_usd),
        working_memory_tokens=_parse_int(
            "WORKING_MEMORY_TOKENS", env.get("WORKING_MEMORY_TOKENS"), d.working_memory_tokens, 1
        ),
        ingest_summaries=(_parse_bool("INGEST_SUMMARIES", env.get("INGEST_SUMMARIES"))
                          if (env.get("INGEST_SUMMARIES") or "").strip() else d.ingest_summaries),
        ingest_summary_budget_usd=_parse_usd(
            "INGEST_SUMMARY_BUDGET_USD", env.get("INGEST_SUMMARY_BUDGET_USD"), d.ingest_summary_budget_usd
        ),
        whisper_model=whisper_model,
        whisper_max_duration_s=_parse_int(
            "WHISPER_MAX_DURATION_S", env.get("WHISPER_MAX_DURATION_S"), d.whisper_max_duration_s, 60
        ),
        notes_dir=_notes_dir(env["NOTES_DIR"]) if (env.get("NOTES_DIR") or "").strip() else d.notes_dir,
        notes_export=(_parse_bool("NOTES_EXPORT", env.get("NOTES_EXPORT"))  # unset: off in a demo (validate)
                      if (env.get("NOTES_EXPORT") or "").strip() else (d.notes_export and not demo_mode)),
        answer_cache=(_parse_bool("ANSWER_CACHE", env.get("ANSWER_CACHE"))
                      if (env.get("ANSWER_CACHE") or "").strip() else d.answer_cache),
        answer_cache_ttl_days=_parse_int(
            "ANSWER_CACHE_TTL_DAYS", env.get("ANSWER_CACHE_TTL_DAYS"), d.answer_cache_ttl_days, 1
        ),
    )

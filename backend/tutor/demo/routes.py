"""Demo-mode HTTP pieces: the visitor sign-in (`POST /api/demo/redeem`), `GET /api/demo/status`, the per-visitor
lockout and its key. The guard itself is the demo branch of the mode middleware in `backend.tutor.api`.

The lockout is separate from `backend.agent.access` (frozen, shared with the HF Space) but uses the same numbers:
`config.PASSCODE_MAX_FAILURES` (5) failures per `access.WINDOW_S` (15 minutes) per key."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.agent import access
from backend.core import config
from backend.tutor.db import session_scope
from backend.tutor.demo import state

PASS_HEADER = "x-access-code"  # the header the SPA already sends its passcode in
REDEEM_PATH = "/api/demo/redeem"
REDEEM_REFUSED = "This link was already used or has expired."
PASS_REQUIRED = "Passcode required"
ENDED_MESSAGE = "This demo has ended."
LOCKED_MESSAGE = "Too many failed attempts. Try again in 15 minutes."
MAX_KEYS = 10_000  # lockout keys kept at most; stale ones are dropped first


def now() -> datetime:
    """The demo clock (tests replace it)."""
    return datetime.now(timezone.utc)


def client_key(request: Request) -> str:
    """The lockout key. Tailscale Funnel appends the visitor's address to X-Forwarded-For, so the LAST entry is the
    one the visitor cannot choose (earlier entries are whatever the visitor sent). Without the header the key is the
    TCP peer. CF-Connecting-IP is never trusted here: no Cloudflare edge sits in front of a demo."""
    forwarded = request.headers.get("x-forwarded-for", "")
    last = forwarded.rsplit(",", 1)[-1].strip()
    if last:
        return last
    return request.client.host if request.client else "unknown"


class Lockout:
    """Failure timestamps per key over a sliding window; thread-safe; at most `max_keys` keys are kept."""

    def __init__(self, *, window_s: float | None = None, max_keys: int = MAX_KEYS) -> None:
        self.window_s = access.WINDOW_S if window_s is None else window_s
        self.max_keys = max_keys
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < self.window_s]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def locked(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            return len(self._recent(key, now)) >= config.PASSCODE_MAX_FAILURES

    def fail(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            if key not in self._failures and len(self._failures) >= self.max_keys:
                for k in list(self._failures):  # drop stale keys, then the oldest ones
                    self._recent(k, now)
                while len(self._failures) >= self.max_keys:
                    self._failures.pop(next(iter(self._failures)))
            self._failures.setdefault(key, []).append(now)


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class RedeemIn(BaseModel):
    ticket: str = Field(max_length=256)


router = APIRouter(prefix="/api/demo")


@router.post("/redeem")
async def redeem(body: RedeemIn, request: Request):
    """Trade the one-use ticket for the visitor pass. Every refusal counts toward the lockout."""
    lockout: Lockout = request.app.state.demo_lockout
    key = client_key(request)
    if lockout.locked(key):
        return error(429, LOCKED_MESSAGE)

    def work() -> dict | None:
        with session_scope(request.app.state.engine) as session:
            try:
                raw_pass, ends_at = state.redeem(session, body.ticket, now())
            except state.Refused:
                return None
            budget = state.status(session, now())["budget_usd"]
            return {"pass": raw_pass, "ends_at": ends_at.isoformat(), "budget_usd": budget}

    out = await run_in_threadpool(work)
    if out is None:
        lockout.fail(key)
        return error(401, REDEEM_REFUSED)
    return out


@router.get("/status")
def status(request: Request):
    with session_scope(request.app.state.engine) as session:
        return state.status(session, now())

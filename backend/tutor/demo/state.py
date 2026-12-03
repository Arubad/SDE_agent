"""Live-demo state: one row holding the sign-in ticket, the session pass, the clock and the spend.

Only SHA-256 hashes of the ticket and pass are stored. `gate` and `record_spend` run on every model call, so each is
one small query on a one-row table."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta
from typing import Callable, Literal

from sqlalchemy import delete, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core import trace
from backend.core.llm import LLMUnavailable
from backend.tutor.models import DemoState

log = logging.getLogger(__name__)

BUDGET_MESSAGE = "This demo's budget is used up."
DEMO_LIMIT_MESSAGE = "A demo can add one new roadmap."


class Refused(Exception):
    """A ticket was refused; the message is `invalid` or `expired`."""


class BudgetUsedUp(LLMUnavailable):
    """The demo's spend reached its budget. Never retried."""

    def __init__(self, message: str = BUDGET_MESSAGE) -> None:
        super().__init__(message)


class DemoLimit(ValueError):
    """A second new roadmap in one demo."""


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row(session: Session, *, lock: bool = False) -> DemoState | None:
    stmt = select(DemoState).where(DemoState.id == 1)
    if lock:  # refresh an identity-map copy too: the locked read must see the committed row, not a stale one
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return session.scalars(stmt).first()


def start(session: Session, *, budget_usd: float, minutes: int = 45, signin_minutes: int = 10, seed_slug: str,
          now: datetime) -> str:
    """Begin a demo, replacing any earlier one. Returns the raw ticket (only its hash is stored)."""
    ticket = secrets.token_urlsafe(32)
    session.execute(delete(DemoState))
    session.add(DemoState(id=1, budget_usd=budget_usd, spent_usd=0, minutes=minutes,
                          signin_deadline=now + timedelta(minutes=signin_minutes),
                          ticket_sha256=_hash(ticket), seed_slug=seed_slug))
    session.flush()
    return ticket


def redeem(session: Session, ticket: str, now: datetime) -> tuple[str, datetime]:
    """Trade the ticket for a pass; the demo clock starts here. One use, until the sign-in window closes."""
    row = _row(session, lock=True)
    if (row is None or row.redeemed_at is not None
            or not hmac.compare_digest(row.ticket_sha256, _hash(ticket or ""))):
        raise Refused("invalid")
    if now > row.signin_deadline:
        raise Refused("expired")
    raw_pass = secrets.token_urlsafe(32)
    row.redeemed_at = now
    row.ends_at = now + timedelta(minutes=row.minutes)
    row.pass_sha256 = _hash(raw_pass)
    session.flush()
    return raw_pass, row.ends_at


def _ended(row: DemoState, now: datetime) -> bool:
    """Over: its 45 minutes are up, nobody signed in within the window, or the budget is used up (spec 4.6)."""
    if float(row.spent_usd) >= float(row.budget_usd):
        return True
    return (now >= row.ends_at) if row.ends_at is not None else (now > row.signin_deadline)


def check_pass(session: Session, raw: str | None, now: datetime) -> Literal["ok", "invalid", "ended"]:
    row = _row(session)
    if row is None or not raw or row.pass_sha256 is None or not hmac.compare_digest(row.pass_sha256, _hash(raw)):
        return "invalid"
    return "ended" if _ended(row, now) else "ok"


def status(session: Session, now: datetime) -> dict:
    """The demo's state; `now` is the server clock (the SPA counts down against it, not the visitor's clock)."""
    row = _row(session)
    if row is None:
        return {"active": False, "redeemed_at": None, "ends_at": None, "signin_deadline": None,
                "budget_usd": None, "spent_usd": None, "ended": False, "budget_left_usd": None,
                "now": now.isoformat()}
    ended = _ended(row, now)
    budget, spent = float(row.budget_usd), float(row.spent_usd)
    return {
        "now": now.isoformat(),
        "active": not ended,
        "redeemed_at": row.redeemed_at.isoformat() if row.redeemed_at else None,
        "ends_at": row.ends_at.isoformat() if row.ends_at else None,
        "signin_deadline": row.signin_deadline.isoformat(),
        "budget_usd": budget,
        "spent_usd": spent,
        "ended": ended,
        "budget_left_usd": max(budget - spent, 0.0),
    }


def record_spend(engine: Engine, usd: float | None) -> None:
    """Add to the spend in its own transaction. Never raises; does nothing when there is no demo row.

    `usd=None` is a model call whose cost is unknown (no price for its model): metering fails closed and the spend
    is raised to the budget, which ends the demo."""
    if usd is not None and not usd:
        return
    try:
        with engine.begin() as conn:
            if usd is None:
                log.error("demo: an LLM call's model has no price; the rest of the budget is recorded as spent")
                conn.execute(text("UPDATE demo_state SET spent_usd = GREATEST(spent_usd, budget_usd) WHERE id = 1"))
            else:
                conn.execute(text("UPDATE demo_state SET spent_usd = spent_usd + :usd WHERE id = 1"), {"usd": usd})
    except Exception:
        log.exception("could not record demo spend")


def gate(engine: Engine) -> None:
    """Refuse a model call once the spend has reached the budget. Fails closed: a database error refuses the call as
    `LLMUnavailable` (never a raw error out of a model span)."""
    try:
        with engine.connect() as conn:
            over = conn.execute(text("SELECT spent_usd >= budget_usd FROM demo_state WHERE id = 1")).scalar()
    except SQLAlchemyError as exc:
        log.warning("demo budget gate: database error (%s); refusing the model call", type(exc).__name__)
        raise LLMUnavailable("Model unavailable") from exc
    if over:
        raise BudgetUsedUp()


def install(engine: Engine) -> Callable[[], None]:
    """Register the gate and the spend recorder as LLM listeners; returns the remover."""
    return trace.add_llm_listener(before=lambda: gate(engine), after=lambda usd: record_spend(engine, usd))

"""Approval records (A1): one durable `approvals` row per approval card the tutor shows.

- `record_pending` writes the row when the card is raised. LangGraph re-runs an interrupting node from the top, so
  the same card can be raised again: the write is idempotent and never reopens a decided row.
- `claim_decision` decides the row on resume, under a row lock. A card past `expires_at` is expired there and then
  (`{"reason": "timeout"}`); a card already decided, expired or abandoned is refused with `ApprovalClosed` (P3).
- `abandon` expires a card a text or action turn left behind (R5, P1: `{"reason": "abandoned"}`);
  `close_for_session` expires the pending cards of a session that ends (`{"reason": "session_ended"}`), inside the
  ending transaction; `expire_due` is the retention sweep of pending rows past their expiry.
- The stored payload is redacted (memory redaction); `payload_sha256` is the hash of the payload as shown, so a
  resume must match what the learner saw.
- Only `kind == "approval"` interrupts are approval cards; quiz and session-start interrupts are not recorded.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from backend.core.redact import redact, redact_obj
from backend.tutor.models import Approval, TutorSession

EXPIRY_S = 86400

_AGENTS = {"create_roadmap": "researcher", "approve_roadmap": "researcher", "replace_plan": "planner"}


class ApprovalClosed(Exception):
    """The card's row is no longer pending (`status`: approved, declined or expired), so it takes no answer."""

    def __init__(self, status: str, card_id: str = ""):
        super().__init__(status)
        self.status = status
        self.card_id = card_id


def is_approval(value: Any) -> bool:
    return isinstance(value, dict) and value.get("kind") == "approval" and isinstance(value.get("id"), str)


def payload_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def agent_for(action: str) -> str:
    """P2: the researcher's two ingest cards, the planner's replan card, else the tutor."""
    return _AGENTS.get(action, "tutor")


def source_for(payload: Any) -> str:
    """P2: a card naming a gated tool (`"tool"` in its payload) is `ask_tool`; otherwise a replan."""
    return "ask_tool" if isinstance(payload, dict) and "tool" in payload else "replan"


def _view(row) -> dict:
    return {"id": row.id, "status": row.status, "expires_at": row.expires_at}


def record_pending(engine: Engine, session_id: uuid.UUID, card: dict) -> dict:
    """Write the card's pending row, unless it exists (then it is left as it is). The stored row's
    `{"id", "status", "expires_at"}`."""
    payload = card["payload"]
    tool = payload.get("tool") if isinstance(payload, dict) else None
    now = func.now()
    stmt = insert(Approval).values(
        id=card["id"], session_id=session_id,
        roadmap_id=select(TutorSession.roadmap_id).where(TutorSession.id == session_id).scalar_subquery(),
        source=source_for(payload), agent=agent_for(card.get("action") or ""), action=card.get("action") or "",
        tool=tool if isinstance(tool, str) else None, summary=redact(str(card.get("summary") or "")),
        payload=redact_obj(payload), payload_sha256=payload_sha256(payload), status="pending",
        created_at=now, expires_at=now + timedelta(seconds=EXPIRY_S),
    ).on_conflict_do_nothing(index_elements=[Approval.id])
    with engine.begin() as conn:
        conn.execute(stmt)
        row = conn.execute(select(Approval.id, Approval.status, Approval.expires_at)
                           .where(Approval.id == card["id"])).one()
    return _view(row)


def claim_decision(engine: Engine, card_id: str, payload_hash: str, approved: bool) -> None:
    """Decide a pending card, in one transaction under a row lock. Past its expiry it is expired instead
    (`ApprovalClosed("expired")`); not pending -> `ApprovalClosed(status)`; another payload -> `ValueError`."""
    closed: str | None = None
    with engine.begin() as conn:
        row = conn.execute(
            select(Approval.status, Approval.payload_sha256, (Approval.expires_at <= func.now()).label("due"))
            .where(Approval.id == card_id).with_for_update()).first()
        if row is None:
            closed = "missing"
        elif row.status == "pending" and row.due:
            conn.execute(update(Approval).where(Approval.id == card_id)
                         .values(status="expired", outcome={"reason": "timeout"}))
            closed = "expired"  # raised after the commit, so the expiry is kept
        elif row.status != "pending":
            closed = row.status
        elif row.payload_sha256 != payload_hash:
            raise ValueError("payload changed")
        else:
            conn.execute(update(Approval).where(Approval.id == card_id)
                         .values(status="approved" if approved else "declined", decided_at=func.now()))
    if closed is not None:
        raise ApprovalClosed(closed, card_id)


def closed_status(engine: Engine, session_id: uuid.UUID, card_id: str) -> str | None:
    """The status of this session's card `card_id` if its row exists and is no longer pending, else None."""
    with engine.connect() as conn:
        status = conn.scalar(select(Approval.status).where(Approval.id == card_id,
                                                           Approval.session_id == session_id))
    return status if status not in (None, "pending") else None


def status_of(engine: Engine, card_id: str) -> dict | None:
    """`{"status", "expires_at"}` of a card's row (None without one). A pending row past its expiry reads as
    `expired`, as a resume would find it."""
    with engine.connect() as conn:
        row = conn.execute(select(Approval.status, Approval.expires_at,
                                  (Approval.expires_at <= func.now()).label("due"))
                           .where(Approval.id == card_id)).first()
    if row is None:
        return None
    return {"status": "expired" if row.status == "pending" and row.due else row.status,
            "expires_at": row.expires_at}


def record_outcome(engine: Engine, card_id: str, outcome: dict) -> None:
    with engine.begin() as conn:
        conn.execute(update(Approval).where(Approval.id == card_id).values(outcome=redact_obj(outcome)))


def abandon(engine: Engine, card_id: str) -> None:
    """A pending card left behind by a text or action turn (R5) is expired, `{"reason": "abandoned"}` (P1)."""
    with engine.begin() as conn:
        conn.execute(update(Approval).where(Approval.id == card_id, Approval.status == "pending")
                     .values(status="expired", outcome={"reason": "abandoned"}))


def close_for_session(conn_or_engine: Connection | Engine, session_id: uuid.UUID) -> int:
    """Expire the session's pending cards, `{"reason": "session_ended"}` (P1): an ended session can never take their
    answer. Given a connection it runs in the caller's transaction; given an engine, in its own. The number
    expired."""
    stmt = (update(Approval).where(Approval.session_id == session_id, Approval.status == "pending")
            .values(status="expired", outcome={"reason": "session_ended"}))
    if isinstance(conn_or_engine, Engine):
        with conn_or_engine.begin() as conn:
            return conn.execute(stmt).rowcount
    return conn_or_engine.execute(stmt).rowcount


def expire_due(engine: Engine) -> int:
    """Expire every pending card past its expiry (`{"reason": "timeout"}`); the number expired."""
    with engine.begin() as conn:
        result = conn.execute(update(Approval).where(Approval.status == "pending", Approval.expires_at <= func.now())
                              .values(status="expired", outcome={"reason": "timeout"}))
    return result.rowcount

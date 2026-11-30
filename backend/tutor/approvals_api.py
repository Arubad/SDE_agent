"""The Approvals API (Phase 6a): every approval card the tutor showed, newest first, and how many still wait.

JSON errors are `{"error": msg}`. All times are ISO 8601 UTC.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.engine import Engine

from backend.tutor.db import session_scope
from backend.tutor.models import Approval, Roadmap

Status = Literal["pending", "approved", "declined", "expired"]

router = APIRouter(prefix="/api")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _item(a: Approval, slug: str, title: str) -> dict:
    return {
        "id": a.id, "session_id": str(a.session_id), "roadmap": slug, "roadmap_title": title, "source": a.source,
        "agent": a.agent, "action": a.action, "tool": a.tool, "summary": a.summary, "payload": a.payload,
        "payload_sha256": a.payload_sha256, "status": a.status, "created_at": _iso(a.created_at),
        "decided_at": _iso(a.decided_at), "expires_at": _iso(a.expires_at), "outcome": a.outcome,
    }


def _list(engine: Engine, status: str | None, roadmap: str | None, limit: int) -> dict:
    with session_scope(engine) as s:
        pending = s.scalar(select(func.count()).select_from(Approval)
                           .where(Approval.status == "pending", Approval.expires_at > func.now()))
        stmt = select(Approval, Roadmap.slug, Roadmap.title).join(Roadmap, Roadmap.id == Approval.roadmap_id)
        if status:
            stmt = stmt.where(Approval.status == status)
        if roadmap:
            stmt = stmt.where(Roadmap.slug == roadmap)
        rows = s.execute(stmt.order_by(Approval.created_at.desc(), Approval.id).limit(limit)).all()
        return {"approvals": [_item(a, slug, title) for a, slug, title in rows], "pending_count": pending}


@router.get("/approvals")
async def list_approvals(request: Request, status: Status | None = None, roadmap: str | None = None,
                         limit: int = Query(50, ge=1, le=200)):
    engine = request.app.state.engine
    if engine is None:
        return JSONResponse({"error": "Database unavailable"}, status_code=503)
    return await asyncio.to_thread(_list, engine, status, roadmap, limit)

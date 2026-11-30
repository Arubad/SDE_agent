"""GET /api/approvals: the list, its filters and order, the pending count and the public-mode passcode."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from backend.agent import access
from backend.core import config
from backend.tutor.api import create_app
from backend.tutor.db import session_scope
from backend.tutor.models import Approval, TutorSession
from backend.tutor.settings import Settings
from backend.tutor.tests.clients import local_client
from backend.tutor.tests.tutor_helpers import new_session
from backend.tutor.tutor import sessions

KEYS = {"id", "session_id", "roadmap", "roadmap_title", "source", "agent", "action", "tool", "summary", "payload",
        "payload_sha256", "status", "created_at", "decided_at", "expires_at", "outcome"}

BASE_URL = "https://tutor.example.com"  # PUBLIC_MODE needs PUBLIC_BASE_URL (P6)


@pytest.fixture(autouse=True)
def _clean(engine):
    access._failures.clear()
    with session_scope(engine) as s:
        s.execute(text("DELETE FROM roadmaps"))
    yield
    access._failures.clear()


def _app(engine, tmp_path, **kw):
    return create_app(Settings(web_dist=tmp_path / "no-dist", notes_dir=tmp_path / "notes", **kw), engine=engine)


@pytest.fixture
def client(engine, tmp_path):
    with local_client(_app(engine, tmp_path)) as c:
        yield c


def _add(engine, sid, *, status="pending", age_s=0, expires_in_s=900, summary="Replace the plan"):
    now = datetime.now(timezone.utc)
    with session_scope(engine) as s:
        rm_id = s.get(TutorSession, uuid.UUID(sid)).roadmap_id
        card = uuid.uuid4().hex
        s.add(Approval(id=card, session_id=uuid.UUID(sid), roadmap_id=rm_id, source="replan", agent="planner",
                       action="replace_plan", summary=summary, payload={"a": 1}, payload_sha256="0" * 64,
                       status=status, created_at=now - timedelta(seconds=age_s),
                       expires_at=now + timedelta(seconds=expires_in_s)))
        return card


def test_list_filters_and_orders(client, engine):
    a, b = new_session(engine), new_session(engine)
    old = _add(engine, a, status="approved", age_s=300, summary="old")
    mid = _add(engine, a, status="pending", age_s=200, summary="mid")
    new = _add(engine, b, status="declined", age_s=100, summary="new")
    body = client.get("/api/approvals").json()
    assert [i["id"] for i in body["approvals"]] == [new, mid, old]
    item = body["approvals"][0]
    assert set(item) == KEYS and item["roadmap_title"] == "Caching" and item["roadmap"].startswith("rm-")
    assert item["created_at"].endswith("+00:00") and item["decided_at"] is None
    assert [i["id"] for i in client.get("/api/approvals?status=pending").json()["approvals"]] == [mid]
    slug_b = item["roadmap"]
    assert [i["id"] for i in client.get(f"/api/approvals?roadmap={slug_b}").json()["approvals"]] == [new]
    assert [i["id"] for i in client.get("/api/approvals?limit=2").json()["approvals"]] == [new, mid]
    assert body["pending_count"] == 1
    unknown = client.get("/api/approvals?roadmap=nope").json()
    assert unknown == {"approvals": [], "pending_count": 1}


def test_pending_count_ignores_overdue(client, engine):
    sid = new_session(engine)
    _add(engine, sid, status="pending", expires_in_s=900)
    _add(engine, sid, status="pending", expires_in_s=-5)
    _add(engine, sid, status="approved")
    assert client.get("/api/approvals").json()["pending_count"] == 1


@pytest.mark.parametrize("query", ["status=bogus", "limit=0", "limit=201", "limit=x"])
def test_bad_status_422(client, query):
    assert client.get(f"/api/approvals?{query}").status_code == 422


def test_public_mode_requires_passcode(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "pw123456")
    with local_client(_app(engine, tmp_path, public_mode=True, public_base_url=BASE_URL)) as c:
        assert c.get("/api/approvals").status_code == 401
        assert c.get("/api/approvals", headers={"X-Access-Code": "pw123456"}).status_code == 200


# ---- ending a session closes its cards (P1) ------------------------------------------------------------------------
def _noop(*a, **kw):
    return None


def _status(engine, card):
    with session_scope(engine) as s:
        row = s.get(Approval, card)
        return row.status, row.outcome


@pytest.mark.parametrize("how", ["end", "idle", "replace"])
def test_ending_a_session_closes_its_pending_cards(client, engine, how):
    sid = new_session(engine)
    other = new_session(engine)
    pending = _add(engine, sid, status="pending")
    decided = _add(engine, sid, status="approved")
    elsewhere = _add(engine, other, status="pending")
    assert client.get("/api/approvals").json()["pending_count"] == 2
    if how == "end":
        sessions.end_session(engine, sid, _noop)
    elif how == "idle":  # R19: the 6 h idle end goes through end_session too
        sessions.end_session(engine, sid, _noop, idle_before=datetime.now(timezone.utc) + timedelta(seconds=60))
    else:  # a new session on the same roadmap ends the active one
        sessions.create_session(engine, sessions.get_session(engine, sid)["roadmap"], "tutor", enqueue=_noop)
    assert _status(engine, pending) == ("expired", {"reason": "session_ended"})
    assert _status(engine, decided) == ("approved", None)
    assert _status(engine, elsewhere) == ("pending", None)
    body = client.get("/api/approvals").json()
    assert body["pending_count"] == 1
    assert [i["id"] for i in client.get("/api/approvals?status=pending").json()["approvals"]] == [elsewhere]
    sessions.end_session(engine, other, _noop)
    assert client.get("/api/approvals").json()["pending_count"] == 0


def test_a_session_found_busy_keeps_its_card(client, engine):
    """An idle end that finds the session used since (R19) leaves it, and its card, as they are."""
    sid = new_session(engine)
    pending = _add(engine, sid, status="pending")
    row = sessions.end_session(engine, sid, _noop, idle_before=datetime.now(timezone.utc) - timedelta(days=1))
    assert row.status == "active"
    assert _status(engine, pending) == ("pending", None)


def test_overdue_pending_reads_and_filters_as_expired(client, engine):
    """A pending row past `expires_at` that the sweep has not reached yet is reported, and filtered, as expired, so
    the page, its filter and the nav count agree."""
    sid = new_session(engine)
    live = _add(engine, sid, status="pending", age_s=30, expires_in_s=900)
    overdue = _add(engine, sid, status="pending", age_s=20, expires_in_s=-5)
    swept = _add(engine, sid, status="expired", age_s=10, expires_in_s=-60)
    body = client.get("/api/approvals").json()
    assert {i["id"]: i["status"] for i in body["approvals"]} == {live: "pending", overdue: "expired",
                                                                  swept: "expired"}
    assert body["pending_count"] == 1
    assert [i["id"] for i in client.get("/api/approvals?status=pending").json()["approvals"]] == [live]
    assert [i["id"] for i in client.get("/api/approvals?status=expired").json()["approvals"]] == [swept, overdue]


def test_approvals_api_returns_redacted_payload(client, engine):
    from backend.tutor.tutor import approvals

    sid = new_session(engine)
    card = {"kind": "approval", "id": uuid.uuid4().hex, "action": "create_roadmap", "summary": "Mail a@b.example",
            "payload": {"tool": "ingest.create_roadmap", "args": {"source_text": "Contact a@b.example now"}}}
    approvals.record_pending(engine, uuid.UUID(sid), card)
    (item,) = client.get("/api/approvals").json()["approvals"]
    assert item["payload"]["args"]["source_text"] == "Contact [email] now"
    assert "a@b.example" not in str(item)

"""Approval records (Phase 6a, A1): a durable row per approval card, written when the card is raised, decided on
resume, expired by age or abandoned by a new turn, swept by retention and deleted with its session."""
import asyncio
import logging
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from backend.core import fake_llm
from backend.core.fake_llm import FakeReply
from backend.tutor.db import session_scope
from backend.tutor.learner.store import set_mastery
from backend.tutor.models import Approval, Roadmap, TutorSession
from backend.tutor.settings import Settings
from backend.tutor.api import create_app
from backend.tutor.tests.clients import local_client
from backend.tutor.tests.test_tutor_researcher import _answer, _gateway, _rt, _to_first_card, MD
from backend.tutor.tests.tutor_helpers import (
    _skill,
    clear_memo,  # noqa: F401 (fixture)
    interrupts,
    make_runtime,
    new_session,
    run,
)
from backend.tutor.tutor import approvals, retention
from backend.tutor.tutor.runtime import ApprovalClosed

CLOSED = "This approval was already answered or has expired. Send a message to carry on."


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _rows(engine, sid) -> list[Approval]:
    with session_scope(engine) as s:
        rows = s.scalars(select(Approval).where(Approval.session_id == uuid.UUID(sid))
                         .order_by(Approval.created_at)).all()
        s.expunge_all()
        return rows


def _row(engine, card_id) -> Approval:
    with session_scope(engine) as s:
        row = s.get(Approval, card_id)
        s.expunge_all()
        return row


def _card(card_id=None, payload=None):
    return {"kind": "approval", "id": card_id or uuid.uuid4().hex, "action": "create_roadmap", "summary": "New",
            "payload": payload or {"tool": "ingest.create_roadmap", "args": {"slug": "s"}}}


def _expire_now(engine, card_id):
    with engine.begin() as c:
        c.execute(update(Approval).where(Approval.id == card_id)
                  .values(expires_at=text("now() - interval '1 second'")))


# --- the researcher's cards, at the runtime ---------------------------------------------------------------

@pytest.mark.anyio
async def test_card_raised_writes_pending_row(engine, clear_memo):  # noqa: F811
    gw = _gateway(engine)
    rt, sid = _rt(engine, gw), new_session(engine)
    events = await _to_first_card(rt, sid)
    (card,) = interrupts(events)
    (row,) = _rows(engine, sid)
    assert (row.id, row.status, row.source, row.agent, row.action, row.tool) == (
        card["id"], "pending", "ask_tool", "researcher", "create_roadmap", "ingest.create_roadmap")
    assert row.payload_sha256 == approvals.payload_sha256(card["payload"])
    assert row.expires_at - row.created_at == timedelta(seconds=86400)
    assert row.decided_at is None and row.outcome is None
    with session_scope(engine) as s:
        assert row.roadmap_id == s.get(TutorSession, uuid.UUID(sid)).roadmap_id
    (event,) = [e for e in events if e["type"] == "interrupt"]
    assert isinstance(event["expires_at"], str)
    assert datetime.fromisoformat(event["expires_at"]) == row.expires_at
    state = await rt.state(sid)
    assert state["approval"] == {"status": "pending", "expires_at": event["expires_at"]}


@pytest.mark.anyio
async def test_record_pending_is_idempotent_and_never_reopens(engine):
    sid = new_session(engine)
    card = _card()
    first = approvals.record_pending(engine, uuid.UUID(sid), card)
    again = approvals.record_pending(engine, uuid.UUID(sid), card)
    assert first == again and first["status"] == "pending" and first["id"] == card["id"]
    assert isinstance(first["expires_at"], datetime)
    approvals.claim_decision(engine, card["id"], approvals.payload_sha256(card["payload"]), True)
    after = approvals.record_pending(engine, uuid.UUID(sid), card)
    assert after["status"] == "approved"
    (row,) = _rows(engine, sid)
    assert row.status == "approved" and row.decided_at is not None


def test_claim_decision_refuses_a_changed_payload(engine):
    sid = new_session(engine)
    card = _card()
    approvals.record_pending(engine, uuid.UUID(sid), card)
    with pytest.raises(ValueError, match="payload changed"):
        approvals.claim_decision(engine, card["id"], approvals.payload_sha256({"other": 1}), True)
    assert _row(engine, card["id"]).status == "pending"
    approvals.claim_decision(engine, card["id"], approvals.payload_sha256(card["payload"]), False)
    with pytest.raises(ApprovalClosed) as e:
        approvals.claim_decision(engine, card["id"], approvals.payload_sha256(card["payload"]), True)
    assert (e.value.status, e.value.card_id) == ("declined", card["id"])
    assert _row(engine, card["id"]).status == "declined"


@pytest.mark.anyio
async def test_approve_and_decline_are_recorded_with_outcome(engine, clear_memo):  # noqa: F811
    gw = _gateway(engine)
    rt, sid = _rt(engine, gw), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    events = await _answer(rt, sid, True)
    (card2,) = interrupts(events)
    row = _row(engine, card["id"])
    assert row.status == "approved" and row.decided_at is not None
    assert row.outcome == {"status": "interrupted"}  # the run went on to the second card
    assert _row(engine, card2["id"]).status == "pending"
    await _answer(rt, sid, True)
    row2 = _row(engine, card2["id"])
    assert row2.status == "approved" and row2.outcome == {"status": "completed"}

    rt, sid = _rt(engine, _gateway(engine)), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    await _answer(rt, sid, False)
    row = _row(engine, card["id"])
    assert row.status == "declined" and row.decided_at is not None and row.outcome == {"status": "completed"}
    assert (await rt.state(sid))["approval"] is None


@pytest.mark.anyio
async def test_outcome_records_the_error_event(engine, clear_memo, monkeypatch):  # noqa: F811
    from backend.tutor.tutor import runtime as runtime_mod
    from backend.tutor.tutor.budget import BudgetExceeded

    gw = _gateway(engine)
    rt, sid = _rt(engine, gw), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    real = rt._stream

    async def failing(graph_input, cfg, session_id):
        async for event in real(graph_input, cfg, session_id):
            yield event
        raise BudgetExceeded("step", "8", "8")

    monkeypatch.setattr(rt, "_stream", failing)
    events = await _answer(rt, sid, True)
    message = BudgetExceeded("step", "8", "8").message
    assert {"type": "error", "message": message} in events
    assert _row(engine, card["id"]).outcome == {"status": "error", "message": message}
    assert runtime_mod.ApprovalClosed is ApprovalClosed


@pytest.mark.anyio
async def test_expired_card_refuses_resume_at_the_runtime(engine, clear_memo):  # noqa: F811
    gw = _gateway(engine)
    rt, sid = _rt(engine, gw), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    _expire_now(engine, card["id"])
    before = await rt.state(sid)
    with pytest.raises(ApprovalClosed) as e:
        await _answer(rt, sid, True)
    assert (e.value.status, e.value.card_id) == ("expired", card["id"])
    row = _row(engine, card["id"])
    assert row.status == "expired" and row.outcome == {"reason": "timeout"} and row.decided_at is None
    assert await rt.pending(sid) == card
    after = await rt.state(sid)
    assert after["approval"]["status"] == "expired"
    assert {**after, "approval": None} == {**before, "approval": None}
    assert [c[0] for c in gw.calls if c[0].startswith("ingest")] == []


@pytest.mark.anyio
async def test_text_turn_abandons_pending_card(engine, clear_memo):  # noqa: F811
    gw = _gateway(engine)
    rt, sid = _rt(engine, gw), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    with fake_llm.script([FakeReply(json={"route": "recap"})]):
        assert interrupts(await run(rt, sid, {"text": "never mind, recap please"})) == []
    assert await rt.pending(sid) is None
    row = _row(engine, card["id"])
    assert row.status == "expired" and row.outcome == {"reason": "abandoned"}
    with pytest.raises(ApprovalClosed) as e:  # the old card cannot be answered afterwards (P3)
        await run(rt, sid, {"resume": {"approved": True, "card": card["id"]}})
    assert e.value.status == "expired"
    assert [c[0] for c in gw.calls if c[0].startswith("ingest")] == []


@pytest.mark.anyio
async def test_replan_card_is_recorded(engine, clear_memo):  # noqa: F811
    spec = {"title": "T", "goals": [], "weekly_hours": None,
            "stages": [{"id": "s1", "title": "S", "skills": [_skill(c) for c in "abcdef"]}]}
    rt, sid = make_runtime(engine), new_session(engine, spec=spec)
    with session_scope(engine) as s:
        slug = s.get(Roadmap, s.get(TutorSession, uuid.UUID(sid)).roadmap_id).slug
    await run(rt, sid, {"action": "plan"})
    set_mastery(engine, slug, "a", 0.9, None)
    set_mastery(engine, slug, "b", 0.9, None)
    (card,) = interrupts(await run(rt, sid, {"action": "plan"}))
    (row,) = _rows(engine, sid)
    assert (row.id, row.source, row.agent, row.action, row.tool, row.status) == (
        card["id"], "replan", "planner", "replace_plan", None, "pending")
    await run(rt, sid, {"resume": {"approved": True, "card": card["id"]}})
    row = _row(engine, card["id"])
    assert row.status == "approved" and row.outcome == {"status": "completed"}


@pytest.mark.anyio
async def test_claim_backfills_rowless_card(engine, clear_memo):  # noqa: F811
    """A card pending across the upgrade that added the table has no row: the answer writes it, then decides it."""
    rt, sid = _rt(engine, _gateway(engine)), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    with engine.begin() as c:
        c.execute(text("DELETE FROM approvals WHERE id = :i"), {"i": card["id"]})
    assert _row(engine, card["id"]) is None
    await _answer(rt, sid, True)
    row = _row(engine, card["id"])
    assert row.status == "approved" and row.decided_at is not None
    assert row.payload_sha256 == approvals.payload_sha256(card["payload"])
    assert row.outcome == {"status": "interrupted"}  # recorded: the run went on to the second card


@pytest.mark.anyio
async def test_disconnect_mid_resumed_turn_records_error_outcome(engine, clear_memo):  # noqa: F811
    rt, sid = _rt(engine, _gateway(engine)), new_session(engine)
    (card,) = interrupts(await _to_first_card(rt, sid))
    stream = rt.run_turn(sid, {"resume": {"approved": True, "card": card["id"]}})
    await stream.__anext__()  # the first event of the resumed turn
    await stream.aclose()  # the consumer leaves
    row = _row(engine, card["id"])
    assert row.status == "approved"
    assert row.outcome == {"status": "error", "message": "The turn did not finish."}


def test_non_approval_interrupts_are_not_recorded(engine):
    assert approvals.is_approval({"kind": "quiz", "id": "x"}) is False
    assert approvals.is_approval({"kind": "session_start"}) is False
    assert approvals.is_approval(None) is False
    assert approvals.is_approval(_card()) is True


def test_agent_and_source_rules():
    assert [approvals.agent_for(a) for a in ("create_roadmap", "approve_roadmap", "replace_plan", "other")] == [
        "researcher", "researcher", "planner", "tutor"]
    assert approvals.source_for({"tool": "ingest.create_roadmap", "args": {}}) == "ask_tool"
    assert approvals.source_for({"old": [], "new": [], "version": 2}) == "replan"


def test_payload_sha256_is_canonical_json():
    import hashlib
    import json

    payload = {"b": 1, "a": ["é", {"z": 2, "y": 3}]}
    want = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8")).hexdigest()
    assert approvals.payload_sha256(payload) == want == approvals.payload_sha256({"a": ["é", {"y": 3, "z": 2}],
                                                                                    "b": 1})


def test_payload_is_redacted_but_hash_is_of_shown_payload(engine):
    sid = new_session(engine)
    payload = {"tool": "ingest.create_roadmap", "args": {"source_text": "Mail me at learner@example.com please"}}
    card = _card(payload=payload)
    approvals.record_pending(engine, uuid.UUID(sid), card)
    row = _row(engine, card["id"])
    assert "learner@example.com" not in str(row.payload)
    assert row.payload["args"]["source_text"].startswith("Mail me at ")
    assert row.payload_sha256 == approvals.payload_sha256(payload)
    assert card["payload"] == payload  # the card itself is untouched


# --- expiry and retention ---------------------------------------------------------------------------------

def test_expire_due_and_retention_step(engine, monkeypatch, caplog):
    approvals.expire_due(engine)  # nothing left over from earlier tests
    sid = new_session(engine)
    due, fresh = _card(), _card()
    for card in (due, fresh):
        approvals.record_pending(engine, uuid.UUID(sid), card)
    _expire_now(engine, due["id"])
    assert approvals.expire_due(engine) == 1
    assert (_row(engine, due["id"]).status, _row(engine, due["id"]).outcome) == ("expired", {"reason": "timeout"})
    assert _row(engine, fresh["id"]).status == "pending" and _row(engine, fresh["id"]).outcome is None
    assert approvals.expire_due(engine) == 0

    calls = []

    async def noop(*a, **kw):
        return 0

    for name in ("end_idle_sessions", "reenqueue_uncurated", "drop_stale_threads", "sweep", "sweep_revoked"):
        monkeypatch.setattr(retention, name, noop)

    def spy(eng):
        calls.append(eng)
        raise RuntimeError("boom")

    monkeypatch.setattr(approvals, "expire_due", spy)

    async def one_pass():
        task = asyncio.create_task(retention.run_forever(engine, None, None, every_s=3600))
        for _ in range(500):  # wait for the warning: the step runs in a thread, so `calls` fills before it fails
            if "expire-approvals failed" in caplog.text:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING, logger=retention.__name__):
        asyncio.run(one_pass())
    assert calls == [engine]
    assert "retention expire-approvals failed: RuntimeError" in caplog.text


def test_abandon_leaves_a_decided_row_alone(engine):
    sid = new_session(engine)
    card = _card()
    approvals.record_pending(engine, uuid.UUID(sid), card)
    approvals.claim_decision(engine, card["id"], approvals.payload_sha256(card["payload"]), True)
    approvals.abandon(engine, card["id"])
    assert _row(engine, card["id"]).status == "approved"


# --- through the HTTP API ---------------------------------------------------------------------------------

@pytest.fixture
def api(engine, tmp_path):
    """The app, with its tutor runtime swapped for one on the researcher's fake gateway."""
    settings = Settings(web_dist=tmp_path / "no-dist", notes_dir=tmp_path / "notes")
    gw = _gateway(engine)
    with local_client(create_app(settings, engine=engine)) as c:
        c.app.state.tutor_runtime = _rt(engine, gw)
        yield c, gw


def _sse_events(r):
    import json

    assert r.status_code == 200, r.text
    out = []
    for block in r.text.split("\n\n"):
        if block.strip():
            fields = dict(line.split(": ", 1) for line in block.split("\n"))
            out.append((fields["event"], json.loads(fields["data"])))
    return out


def _research_over_http(c, sid):
    with fake_llm.script([FakeReply(tool_uses=[("web__search", {"query": "probes"})]), FakeReply(text=MD)]):
        events = _sse_events(c.post(f"/api/sessions/{sid}/turn",
                                    json={"action": "research", "topic": "kubernetes probes"}))
    [event] = [d for n, d in events if n == "interrupt"]
    return event


def test_resume_of_decided_card_is_409(api, engine, clear_memo):  # noqa: F811
    c, gw = api
    sid = new_session(engine)
    event = _research_over_http(c, sid)
    card = event["value"]
    assert isinstance(event["expires_at"], str)
    body = {"resume": {"approved": True, "card": card["id"]}}
    first = _sse_events(c.post(f"/api/sessions/{sid}/turn", json=body))
    assert first[-1][0] == "done"
    r = c.post(f"/api/sessions/{sid}/turn", json=body)
    assert r.status_code == 409 and r.json() == {"error": CLOSED}
    assert [name for name, _, _ in gw.calls].count("ingest.create_roadmap") == 1
    state = c.get(f"/api/sessions/{sid}").json()
    assert state["pending"]["action"] == "approve_roadmap" and state["approval"]["status"] == "pending"


def test_expired_card_refuses_resume(api, engine, clear_memo):  # noqa: F811
    c, gw = api
    sid = new_session(engine)
    card = _research_over_http(c, sid)["value"]
    _expire_now(engine, card["id"])
    before = c.get(f"/api/sessions/{sid}").json()
    r = c.post(f"/api/sessions/{sid}/turn", json={"resume": {"approved": True, "card": card["id"]}})
    assert r.status_code == 409 and r.json() == {"error": CLOSED}
    row = _row(engine, card["id"])
    assert row.status == "expired" and row.outcome == {"reason": "timeout"}
    after = c.get(f"/api/sessions/{sid}").json()
    assert after["pending"] == before["pending"] == card
    assert after["approval"]["status"] == "expired"
    assert [name for name, _, _ in gw.calls if name.startswith("ingest")] == []


def test_resume_with_changed_payload_hash_is_bad_resume(api, engine, clear_memo):  # noqa: F811
    c, gw = api
    sid = new_session(engine)
    card = _research_over_http(c, sid)["value"]
    with engine.begin() as conn:  # the stored hash is no longer the shown card's
        conn.execute(update(Approval).where(Approval.id == card["id"]).values(payload_sha256="0" * 64))
    r = c.post(f"/api/sessions/{sid}/turn", json={"resume": {"approved": True, "card": card["id"]}})
    assert r.status_code == 422, r.text  # BadResume is 422 (docs/platform/tutor.md)
    row = _row(engine, card["id"])
    assert row.status == "pending" and row.decided_at is None and row.outcome is None
    assert [name for name, _, _ in gw.calls if name.startswith("ingest")] == []


def test_rows_go_with_their_session(api, engine):
    c, _ = api
    sid = new_session(engine, status="ended")
    card = _card()
    approvals.record_pending(engine, uuid.UUID(sid), card)
    assert len(_rows(engine, sid)) == 1
    assert c.delete(f"/api/sessions/{sid}").status_code == 204
    assert _rows(engine, sid) == [] and _row(engine, card["id"]) is None

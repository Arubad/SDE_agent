"""Demo state: ticket, pass, clock, spend gate and the one-roadmap limit."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from backend.core import llm, trace
from backend.tutor.db import session_scope
from backend.tutor.demo import state
from backend.tutor.repo import create_roadmap

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean(engine):
    def wipe():
        with session_scope(engine) as s:
            s.execute(text("DELETE FROM demo_state"))
            s.execute(text("DELETE FROM roadmaps"))
    wipe()
    yield
    wipe()


def _start(engine, **kw):
    with session_scope(engine) as s:
        return state.start(s, budget_usd=kw.pop("budget_usd", 1.0), seed_slug="kubernetes", now=NOW, **kw)


def test_ticket_is_single_use_and_expires(engine):
    ticket = _start(engine)
    with session_scope(engine) as s:
        raw_pass, _ = state.redeem(s, ticket, NOW)
        assert raw_pass and raw_pass != ticket
    with session_scope(engine) as s:
        with pytest.raises(state.Refused) as e:
            state.redeem(s, ticket, NOW)
        assert str(e.value) == "invalid"
    ticket = _start(engine)
    with session_scope(engine) as s:
        with pytest.raises(state.Refused) as e:
            state.redeem(s, ticket, NOW + timedelta(minutes=10, seconds=1))
        assert str(e.value) == "expired"
    with session_scope(engine) as s:
        with pytest.raises(state.Refused) as e:
            state.redeem(s, "nope", NOW)
        assert str(e.value) == "invalid"


def test_only_hashes_are_stored(engine):
    ticket = _start(engine)
    with session_scope(engine) as s:
        raw_pass, _ = state.redeem(s, ticket, NOW)
    with session_scope(engine) as s:
        row = s.execute(text("SELECT ticket_sha256, pass_sha256 FROM demo_state")).one()
    assert ticket not in row and raw_pass not in row and len(row[0]) == 64 and len(row[1]) == 64


def test_redeem_sets_45_minute_end(engine):
    ticket = _start(engine)
    with session_scope(engine) as s:
        _, ends_at = state.redeem(s, ticket, NOW)
    assert ends_at == NOW + timedelta(minutes=45)


def test_check_pass_states(engine):
    ticket = _start(engine)
    with session_scope(engine) as s:
        raw_pass, ends_at = state.redeem(s, ticket, NOW)
    with session_scope(engine) as s:
        assert state.check_pass(s, raw_pass, NOW + timedelta(minutes=1)) == "ok"
        assert state.check_pass(s, "wrong", NOW) == "invalid"
        assert state.check_pass(s, None, NOW) == "invalid"
        assert state.check_pass(s, raw_pass, ends_at) == "ended"


def test_status_ended_when_nobody_signs_in(engine):
    _start(engine)
    with session_scope(engine) as s:
        before = state.status(s, NOW + timedelta(minutes=5))
        after = state.status(s, NOW + timedelta(minutes=10, seconds=1))
    assert before["ended"] is False and before["active"] is True
    assert after["ended"] is True
    assert before["budget_left_usd"] == pytest.approx(1.0)
    assert before["signin_deadline"] == (NOW + timedelta(minutes=10)).isoformat()


def test_record_spend_accumulates(engine):
    _start(engine)
    for _ in range(3):
        state.record_spend(engine, 0.1)
    with session_scope(engine) as s:
        st = state.status(s, NOW)
    assert st["spent_usd"] == pytest.approx(0.3)
    assert st["budget_left_usd"] == pytest.approx(0.7)


def test_gate_refuses_after_budget(engine):
    _start(engine, budget_usd=0.10)
    state.gate(engine)
    state.record_spend(engine, 0.10)
    with pytest.raises(state.BudgetUsedUp) as e:
        state.gate(engine)
    assert str(e.value) == "This demo's budget is used up."
    assert isinstance(e.value, llm.LLMUnavailable)


def test_no_demo_row_means_no_gate_and_no_limit(engine):
    state.gate(engine)
    state.record_spend(engine, 5.0)
    with session_scope(engine) as s:
        create_roadmap(s, slug="one-rm", title="One", source_text="x")
        create_roadmap(s, slug="two-rm", title="Two", source_text="x")
        assert state.status(s, NOW)["active"] is False


def test_second_roadmap_refused_in_demo(engine):
    with session_scope(engine) as s:
        create_roadmap(s, slug="kubernetes", title="K8s", source_text="x")
    _start(engine)
    with session_scope(engine) as s:
        create_roadmap(s, slug="mine", title="Mine", source_text="x")
    with session_scope(engine) as s:
        with pytest.raises(state.DemoLimit) as e:
            create_roadmap(s, slug="another", title="Another", source_text="x")
        assert str(e.value) == "A demo can add one new roadmap."
        assert isinstance(e.value, ValueError)


def test_install_gates_and_records_llm_spans(engine, monkeypatch):
    monkeypatch.setattr(trace, "span_cost", lambda attrs: 0.10)
    _start(engine, budget_usd=0.10)
    remove = state.install(engine)
    try:
        with trace.Trace().span("x", kind="llm"):
            pass
        with pytest.raises(state.BudgetUsedUp):
            with trace.Trace().span("y", kind="llm"):
                pass
    finally:
        remove()
    with trace.Trace().span("z", kind="llm"):
        pass


def test_gate_fails_closed_when_the_database_is_down():
    from sqlalchemy import create_engine
    down = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/nope", connect_args={"connect_timeout": 2})
    try:
        with pytest.raises(llm.LLMUnavailable) as e:
            state.gate(down)
        assert str(e.value) == "Model unavailable" and not isinstance(e.value, state.BudgetUsedUp)
    finally:
        down.dispose()


def test_concurrent_creates_in_a_demo_add_only_one_roadmap(engine):
    """Two sessions race to add the demo's one new roadmap: the demo row lock serialises them."""
    import threading
    import time

    _start(engine)
    a_created, b_started = threading.Event(), threading.Event()
    results: dict[str, object] = {}

    def a():
        try:
            with session_scope(engine) as s:
                create_roadmap(s, slug="race-a", title="A", source_text="x")
                a_created.set()
                b_started.wait(5)
                time.sleep(0.3)  # B is now waiting for the row lock (or, without it, has already passed the check)
            results["a"] = "ok"
        except Exception as exc:  # noqa: BLE001
            a_created.set()
            results["a"] = exc

    def b():
        a_created.wait(5)
        b_started.set()
        try:
            with session_scope(engine) as s:
                create_roadmap(s, slug="race-b", title="B", source_text="x")
            results["b"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["b"] = exc

    threads = [threading.Thread(target=a), threading.Thread(target=b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results["a"] == "ok"
    assert isinstance(results["b"], state.DemoLimit), results
    with session_scope(engine) as s:
        assert s.execute(text("SELECT count(*) FROM roadmaps")).scalar() == 1


def _spent(engine):
    with session_scope(engine) as s:
        return state.status(s, NOW)


def test_unknown_spend_exhausts_the_budget(engine, caplog):
    """Fail closed: an LLM call whose cost is unknown (no price) uses up what is left of the budget."""
    _start(engine, budget_usd=0.50)
    state.record_spend(engine, 0.10)
    state.record_spend(engine, None)
    st = _spent(engine)
    assert st["spent_usd"] == pytest.approx(0.50) and st["budget_left_usd"] == 0.0
    assert "no price" in caplog.text
    with pytest.raises(state.BudgetUsedUp):
        state.gate(engine)
    state.record_spend(engine, None)  # never more than the budget
    assert _spent(engine)["spent_usd"] == pytest.approx(0.50)


def test_install_exhausts_the_budget_on_an_unpriced_model(engine, caplog):
    _start(engine, budget_usd=1.0)
    remove = state.install(engine)
    try:
        with trace.Trace().span("x", kind="llm") as s:
            s.set(model="my-foundry-deployment", input_tokens=500, output_tokens=50)
        with pytest.raises(state.BudgetUsedUp):
            with trace.Trace().span("y", kind="llm"):
                pass
    finally:
        remove()
    assert _spent(engine)["budget_left_usd"] == 0.0
    assert "my-foundry-deployment" in caplog.text


def test_budget_used_up_ends_the_demo(engine):
    """Spec 4.6 (R-P2-17): when the budget is gone the demo is over, not just its model calls."""
    ticket = _start(engine, budget_usd=0.25)
    with session_scope(engine) as s:
        raw_pass, _ = state.redeem(s, ticket, NOW)
    later = NOW + timedelta(minutes=5)
    with session_scope(engine) as s:
        assert state.check_pass(s, raw_pass, later) == "ok"
        assert state.status(s, later)["ended"] is False
    state.record_spend(engine, 0.25)
    with session_scope(engine) as s:
        st = state.status(s, later)
        assert st["ended"] is True and st["active"] is False and st["budget_left_usd"] == 0.0
        assert state.check_pass(s, raw_pass, later) == "ended"
        assert state.check_pass(s, "wrong", later) == "invalid"


def test_status_carries_the_server_clock(engine):
    with session_scope(engine) as s:
        assert state.status(s, NOW)["now"] == NOW.isoformat()  # no demo row
    _start(engine)
    with session_scope(engine) as s:
        assert state.status(s, NOW)["now"] == NOW.isoformat()

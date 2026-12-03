import pytest

from backend.core import config, trace
from backend.core.cost import span_cost


def _tokens(s):
    s.set(model=config.HAIKU_MODEL, input_tokens=1000, output_tokens=100)


def test_before_can_stop_an_llm_span():
    def deny():
        raise RuntimeError("no budget")

    remove = trace.add_llm_listener(before=deny)
    try:
        t = trace.Trace("t")
        ran = []
        with pytest.raises(RuntimeError, match="no budget"):
            with t.span("x", kind="llm"):
                ran.append(1)
        assert ran == []
        assert t.spans == []  # refused spans are not left half-open
    finally:
        remove()


def test_after_gets_span_cost():
    got = []
    remove = trace.add_llm_listener(after=got.append)
    try:
        with trace.Trace("t").span("x", kind="llm") as s:
            _tokens(s)
    finally:
        remove()
    assert got == [span_cost(s.attrs)]
    assert got[0] > 0


def test_listener_gets_cost_of_failed_call():
    got = []
    remove = trace.add_llm_listener(after=got.append)
    try:
        with pytest.raises(ValueError):
            with trace.Trace("t").span("x", kind="llm") as s:
                _tokens(s)
                raise ValueError("boom")
    finally:
        remove()
    assert got == [span_cost(s.attrs)] and got[0] > 0


def test_after_errors_are_swallowed():
    def bad(_c):
        raise RuntimeError("listener bug")

    remove = trace.add_llm_listener(after=bad)
    try:
        with trace.Trace("t").span("x", kind="llm"):
            pass
    finally:
        remove()


def test_step_spans_do_not_notify():
    calls = []
    remove = trace.add_llm_listener(before=lambda: calls.append("b"), after=lambda c: calls.append("a"))
    try:
        with trace.Trace("t").span("x"):
            pass
    finally:
        remove()
    assert calls == []


def test_remove_listener():
    calls = []
    remove = trace.add_llm_listener(before=lambda: calls.append("b"), after=lambda c: calls.append("a"))
    remove()
    remove()  # idempotent
    with trace.Trace("t").span("x", kind="llm"):
        pass
    assert calls == []


def test_tokens_without_a_price_reach_listeners_as_unknown(caplog):
    """A model with no price (a Foundry deployment name, a dated id) must not look free to a listener."""
    got = []
    remove = trace.add_llm_listener(after=got.append)
    try:
        with trace.Trace("t").span("x", kind="llm") as s:
            s.set(model="my-foundry-deployment", input_tokens=1000, output_tokens=100)
        with trace.Trace("t").span("y", kind="llm") as s:
            s.set(model="my-foundry-deployment")  # no tokens: nothing was used, nothing to price
    finally:
        remove()
    assert got == [None, 0.0]
    assert "my-foundry-deployment" in caplog.text and "no price" in caplog.text
    assert span_cost({"model": "my-foundry-deployment", "input_tokens": 1000}) == 0.0  # cost.py itself unchanged


def test_a_broken_price_table_never_replaces_the_calls_own_exception(monkeypatch):
    def broken(_attrs):
        raise ValueError("bad PRICE_TABLE_JSON")

    monkeypatch.setattr(trace, "span_cost", broken)
    got = []
    remove = trace.add_llm_listener(after=got.append)
    try:
        with pytest.raises(KeyError, match="the model call failed"):
            with trace.Trace("t").span("x", kind="llm") as s:
                _tokens(s)
                raise KeyError("the model call failed")
        with trace.Trace("t").span("y", kind="llm") as s:  # and a successful call does not raise either
            _tokens(s)
    finally:
        remove()
    assert got == [None, None]  # unknown, not free

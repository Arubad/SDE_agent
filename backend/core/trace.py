"""Lightweight request tracing: nested spans with timings, token usage and status.

Each chat request gets a Trace (held in a ContextVar so tools and LLM helpers can add spans
without plumbing). The trace is streamed to the UI and logged as one JSON line per request.
"""
from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

from backend.core.cost import has_price, span_cost
from backend.core.redact import redact_obj

_log = logging.getLogger(__name__)

_listeners: list[tuple[Callable[[], None] | None, Callable[[float | None], None] | None]] = []
_listeners_lock = threading.Lock()


def add_llm_listener(*, before: Callable[[], None] | None = None,
                     after: Callable[[float | None], None] | None = None) -> Callable[[], None]:
    """Process-global hooks on kind="llm" spans. `before()` runs as the span opens and may raise to
    refuse the call (the span is then not recorded). `after(cost_usd)` runs as it closes, even on
    error; its exceptions are logged and swallowed. `cost_usd` is None when the cost is unknown: the
    span used tokens of a model with no price, or the price table failed. Returns a function that
    removes the listener."""
    entry = (before, after)
    with _listeners_lock:
        _listeners.append(entry)

    def remove() -> None:
        with _listeners_lock:
            if entry in _listeners:
                _listeners.remove(entry)

    return remove


def _snapshot() -> list[tuple[Callable[[], None] | None, Callable[[float | None], None] | None]]:
    with _listeners_lock:
        return list(_listeners)


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
               "cache_write_5m_tokens", "cache_write_1h_tokens")


def _listener_cost(attrs: dict) -> float | None:
    """The span's cost for listeners; None when unknown. Never raises: it runs in a `finally`, where an error
    would replace the model call's own exception."""
    try:
        cost = span_cost(attrs)
        if not cost and any(attrs.get(k) for k in _TOKEN_KEYS) and not has_price(attrs.get("model")):
            _log.error("llm span used tokens but model %r has no price (PRICE_TABLE_JSON); its cost is unknown",
                       attrs.get("model"))
            return None
        return cost
    except Exception:
        _log.exception("llm span cost failed; its cost is unknown")
        return None


_current: contextvars.ContextVar["Trace | None"] = contextvars.ContextVar("current_trace", default=None)


@dataclass
class Span:
    name: str
    kind: str
    start: float
    attrs: dict = field(default_factory=dict)
    end: float | None = None
    status: str = "ok"

    def set(self, **attrs: Any) -> None:
        self.attrs.update({k: v for k, v in attrs.items() if v is not None})

    def to_dict(self, t0: float) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "start_ms": round((self.start - t0) * 1000),
            "duration_ms": round(((self.end or time.perf_counter()) - self.start) * 1000),
            "status": self.status,
            **self.attrs,
        }


class Trace:
    def __init__(self, name: str = "request"):
        self.id = uuid.uuid4().hex[:12]
        # The OpenTelemetry trace id the export uses (32 hex), so a link to the trace in Phoenix is known up front.
        self.otel_id = uuid.uuid4().hex
        self.name = name
        self.t0 = time.perf_counter()
        self.wall_t0: float = time.time()
        self.spans: list[Span] = []
        self.llm_calls = 0

    @contextmanager
    def span(self, name: str, kind: str = "step", **attrs: Any):
        listeners = _snapshot() if kind == "llm" else []
        for before, _after in listeners:
            if before is not None:
                before()  # may raise: the call is refused before any span exists
        s = Span(name=name, kind=kind, start=time.perf_counter(), attrs=dict(attrs))
        self.spans.append(s)
        try:
            yield s
        except BaseException as e:
            s.status = "error"
            s.set(error=f"{type(e).__name__}: {str(e)[:300]}")
            raise
        finally:
            s.end = time.perf_counter()
            if listeners:
                cost = _listener_cost(s.attrs)
                for _before, after in listeners:
                    if after is not None:
                        try:
                            after(cost)
                        except Exception:
                            _log.exception("llm span after-listener failed")

    def count_llm_call(self) -> None:
        self.llm_calls += 1

    def summary(self) -> dict:
        spans = [s.to_dict(self.t0) for s in self.spans]
        input_tokens = sum(s.get("input_tokens", 0) for s in spans)
        cache_read = sum(s.get("cache_read_tokens", 0) for s in spans)
        cache_write = sum(s.get("cache_write_tokens", 0) for s in spans)
        prompt_tokens = cache_read + cache_write + input_tokens
        return {
            "trace_id": self.id,
            "otel_trace_id": self.otel_id,
            "name": self.name,
            "total_ms": round((time.perf_counter() - self.t0) * 1000),
            "llm_calls": self.llm_calls,
            "input_tokens": input_tokens,
            "output_tokens": sum(s.get("output_tokens", 0) for s in spans),
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "cache_hit_rate": round(cache_read / prompt_tokens, 3) if prompt_tokens else 0.0,
            "cost_usd": round(sum(span_cost(s) for s in spans if s["kind"] == "llm"), 6),
            "spans": spans,
        }

    def log(self) -> None:
        print("[TRACE] " + json.dumps(redact_obj(self.summary()), default=str), flush=True)


def current_trace() -> Trace:
    """The active request trace, or a throwaway one (offline scripts, MCP calls from IDEs)."""
    return _current.get() or Trace("untraced")


def start_trace(name: str) -> Trace:
    trace = Trace(name)
    _current.set(trace)
    return trace

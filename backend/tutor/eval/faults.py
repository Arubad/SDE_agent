"""Fault injection for the fault eval (plan decision B4): at the MCP gateway boundary, and in the job worker.

`FaultyGateway(inner, kind=..., server=...)` stands where the tutor and the jobs call the gateway (see
`tutor_stack(wrap_gateway=...)`). Every call to one server's tools (`<server>.*` or `<server>__*`; `server` is the
registry namespace, e.g. `kb`, `web`, `browser`) after the first `after` of them is answered with the fault and never
reaches `inner`:
- `http_500`: `{"error": "tool server returned HTTP 500"}`;
- `malformed_json`: `{"data": "{\\"results\\": [{\\"title\\": \\"Cache-Con"}`, a JSON document cut short;
- `server_outage`: `{"error": "server <server> is unavailable"}`, and while the outage is on `tool_defs` omits that
  server's tools.
Anything else (other servers, `release`, `registry`, ...) is delegated to `inner`. The counters (`calls`, `faulted`,
`hidden_listings`) prove a fault fired: a scenario that never reached the faulted server measured nothing.

`crash_worker_once(handlers, job_kind)` simulates a worker process dying mid-job: the first call of that handler
raises `WorkerCrash`, a BaseException, so the worker's `except Exception` cannot record it and the claimed job is
left `running` until its lease expires."""
from __future__ import annotations

import threading
from typing import Any

from backend.tutor.mcp.gateway import CallContext

FAULT_KINDS = ("http_500", "malformed_json", "server_outage")
HTTP_500_ERROR = "tool server returned HTTP 500"
MALFORMED_DATA = '{"results": [{"title": "Cache-Con'


class WorkerCrash(BaseException):
    """The worker process died while it held a job (injected)."""


class FaultyGateway:
    def __init__(self, inner: Any, *, kind: str, server: str, after: int = 0):
        if kind not in FAULT_KINDS:
            raise ValueError(f"kind must be one of {', '.join(FAULT_KINDS)} (got {kind!r})")
        if after < 0:
            raise ValueError("after must be >= 0")
        self.inner, self.kind, self.server, self.after = inner, kind, server, after
        self.calls = 0  # calls to the server's tools seen
        self.faulted = 0  # of those, answered with the fault
        self.hidden_listings = 0  # tool_defs listings the outage removed the server's tools from
        self._lock = threading.Lock()  # call_sync comes from worker threads

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    @property
    def triggered(self) -> bool:
        return self.faulted > 0 or self.hidden_listings > 0

    def counters(self) -> dict:
        return {"calls": self.calls, "faulted": self.faulted, "hidden_listings": self.hidden_listings}

    def owns(self, name: str) -> bool:
        return name.startswith((self.server + ".", self.server + "__"))

    def _down(self) -> bool:
        """The outage is on once the first `after` calls are spent."""
        return self.calls >= self.after

    def _fault(self, name: str) -> dict | None:
        if not self.owns(name):
            return None
        with self._lock:
            self.calls += 1
            if self.calls <= self.after:
                return None
            self.faulted += 1
        if self.kind == "http_500":
            return {"error": HTTP_500_ERROR}
        if self.kind == "malformed_json":
            return {"data": MALFORMED_DATA}
        return {"error": f"server {self.server} is unavailable"}

    def _traced(self, name: str, ctx: CallContext | None, out: dict) -> dict:
        """A `mcp:<name>` tool span like the gateway's, so the turn's trace shows the faulted call."""
        trace = getattr(ctx, "trace", None)
        if trace is not None:
            canonical = name.replace("__", ".", 1)
            with trace.span(f"mcp:{canonical}", kind="tool", tool=canonical, fault=self.kind) as span:
                span.set(ok="error" not in out, latency_ms=0)
        return out

    async def tool_defs(self, agent: str) -> list[dict]:
        defs = await self.inner.tool_defs(agent)
        if self.kind != "server_outage" or not self._down():
            return defs
        kept = [d for d in defs if not self.owns(d["name"])]
        if len(kept) < len(defs):
            with self._lock:
                self.hidden_listings += 1
        return kept

    async def call(self, wire_or_canonical: str, args: dict, ctx: CallContext) -> dict:
        out = self._fault(wire_or_canonical)
        if out is None:
            return await self.inner.call(wire_or_canonical, args, ctx)
        return self._traced(wire_or_canonical, ctx, out)

    def call_sync(self, name: str, args: dict, ctx: CallContext, timeout: float | None = None) -> dict:
        out = self._fault(name)
        if out is None:
            return self.inner.call_sync(name, args, ctx, timeout)
        return self._traced(name, ctx, out)


def crash_worker_once(handlers: dict, job_kind: str) -> dict:
    """A copy of `handlers` whose `job_kind` handler raises `WorkerCrash` on its first call (the worker has claimed
    the job by then: `run_one` claims before it calls the handler), then runs the real handler. The wrapper's
    `crashes` attribute counts the crashes raised. KeyError for an unknown kind."""
    real = handlers[job_kind]
    lock = threading.Lock()

    def crashing(ctx, job):
        with lock:
            first = crashing.crashes == 0
            if first:
                crashing.crashes += 1
        if first:
            raise WorkerCrash(f"worker crashed while running a {job_kind} job")
        return real(ctx, job)

    crashing.crashes = 0
    return {**handlers, job_kind: crashing}


__all__ = ["FAULT_KINDS", "HTTP_500_ERROR", "MALFORMED_DATA", "FaultyGateway", "WorkerCrash", "crash_worker_once"]

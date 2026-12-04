# Trace view and Space cleanup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A per-turn trace waterfall in the web app's Agent timeline with an owner-only "Open in Phoenix" link, and the Hugging Face Space code removed from the repo.

**Architecture:** `Trace` gains a 32-hex OpenTelemetry id that `export_trace` uses as the root's trace id, so the
`done` event can carry `otel_trace_id` and, outside demo mode when `PHOENIX_UI_URL` is set,
`phoenix_url = <PHOENIX_UI_URL>/redirects/traces/<otel_trace_id>`. The web `Timeline` renders the spans it already
receives as a waterfall with expandable attribute lists.

**Tech Stack:** Python 3.12, OpenTelemetry SDK, FastAPI; React + TypeScript, Vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-12-04-trace-view-and-space-cleanup-design.md`

## Global Constraints

- `fastmcp>=3.4,<4` stays in this plan (the MCP upgrade is separate).
- Never read or print `backend/.env`; never push without the owner's yes.
- Values render as text, never HTML.
- Demo mode never emits `phoenix_url`.

## Review Focus

- A turn with zero spans, or a span of 0 ms, still renders (bar has a minimum width, no division by zero when
  `total_ms` is 0).
- A span attribute that is an object or list renders as JSON text, not `[object Object]`.
- `PHOENIX_UI_URL` with a trailing `/` does not produce `//redirects`.
- Two traces never share an `otel_trace_id`.
- Old `done` events without `otel_trace_id` / `phoenix_url` (e.g. recorded fixtures) still render.

---

### Task 1: Remove the Space from the repo

**Files:** delete `app.py`, `deploy_to_hf.py`, `backend/tests/test_deploy_isolation.py`; modify `requirements.txt`,
`README.md`, `backend/.env.example`, `backend/tutor/settings.py` (comment), `compose.yaml` (comment),
`docker/api.Dockerfile` (comment), `docs/platform/{running-locally,tutor,evals}.md`.

- [ ] Delete the three files; drop `gradio` and `spaces` from `requirements.txt`, reword its header, update the
      `fastmcp` comment ("kept until the MCP 2 upgrade").
- [ ] README: remove the HF front matter, Space live-demo link (→ https://arubad.github.io/demo/roadmap-tutor/),
      Gradio/ZeroGPU deployment section, `.hf.space/mcp/` example (→ local stack URL), `app.py` layout line.
- [ ] Comments/docs that cite `deploy_to_hf.py` keep the choice and drop the Space reason; running-locally hosting
      notes drop the ZeroGPU line.
- [ ] `git remote remove space`.
- [ ] Run `backend/venv/bin/python -m pytest -q -x backend` (or the repo's usual command) → green; `git grep -n -i
      'gradio\|zerogpu\|deploy_to_hf'` outside `docs/superpowers/` shows only intentional history.
- [ ] Commit.

### Task 2: OpenTelemetry id and Phoenix URL on the turn trace

**Files:** `backend/core/trace.py`, `backend/tutor/telemetry.py`, `backend/tutor/settings.py`,
`backend/tutor/tutor/runtime.py`, `compose.yaml`; tests in `backend/tutor/tests/test_telemetry.py`, the runtime /
settings tests.

**Interfaces — Produces:** `Trace.otel_id: str` (32 lowercase hex, non-zero); `Trace.summary()["otel_trace_id"]`;
`Settings.phoenix_ui_url: str | None` from `PHOENIX_UI_URL` (trailing `/` stripped); `done` event's
`trace["phoenix_url"]` only when set and not demo mode.

- [ ] Tests: `test_export_uses_trace_otel_id` (exported root and children have `trace_id == int(trace.otel_id, 16)`);
      `test_otel_ids_unique`; settings parse + strip; runtime `done` event has `phoenix_url ==
      "http://127.0.0.1:6006/redirects/traces/<otel_trace_id>"` when set, absent when unset, absent in demo mode.
- [ ] Implement: `export_trace` starts the root under a `NonRecordingSpan(SpanContext(trace_id=int(otel_id,16),
      span_id=<random>, is_remote=True, trace_flags=SAMPLED))` parent context; runtime adds `phoenix_url`.
- [ ] `compose.yaml` api env: `PHOENIX_UI_URL: http://127.0.0.1:6006`; the demo compose overrides it to empty.
- [ ] Tests green; commit.

### Task 3: Waterfall in the Agent timeline

**Files:** `web/src/tutor/Timeline.tsx`, `web/src/tutor/chat.ts` (types + a pure `waterfall()` helper),
`web/src/styles.css`, tests `web/src/tutor/chat.test.ts`, new `web/src/tutor/Timeline.test.tsx`; E2E
`web/e2e/tutor.spec.ts` step 4.

**Interfaces — Consumes:** `TurnTrace.otel_trace_id?: string`, `TurnTrace.phoenix_url?: string`.
**Produces:** `waterfall(t: TurnTrace): { span: Span; leftPct: number; widthPct: number }[]` (start order,
`widthPct >= 0.5`, safe when `total_ms` is 0); `spanDetails(s: Span): [string, string][]` (attrs minus
name/kind/start_ms/duration_ms/status, objects as JSON).

- [ ] Unit tests for `waterfall` and `spanDetails` (Review Focus cases), and `Timeline.test.tsx`: an expanded turn
      lists a row per span (role `list` named "Trace"), an error span is marked, expanding a span shows its
      attributes, "Open in Phoenix" appears only when `phoenix_url` is present and has `target=_blank` /
      `rel=noopener noreferrer`.
- [ ] Implement; keep today's summary, nodes and lanes.
- [ ] E2E step 4: expand the newest turn and see the "Trace" list.
- [ ] `npm test`, `npx tsc --noEmit` (or the build), E2E tutor spec → green; commit.

### Task 4: Docs and full verification

- [ ] `docs/platform/running-locally.md` tracing section: `PHOENIX_UI_URL` and the link; `docs/platform/tutor.md`
      timeline paragraph: the waterfall; README feature line if the timeline is mentioned.
- [ ] Full backend pytest and web unit + E2E suites; commit.

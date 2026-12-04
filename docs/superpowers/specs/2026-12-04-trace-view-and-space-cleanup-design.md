# Trace view in the app, and retiring the Hugging Face Space

Approved by the owner on 2026-12-04 ("you can do the cleaning and trace link like you mentioned. I have approved
that"). Two small, independent changes; both close Blueprint 02 items.

## Why

- **Trace links (Blueprint 02 gap).** The blueprint wants every agent run traceable from the UI. Phoenix runs only on
  the owner's laptop (`127.0.0.1:6006`) and the demo stack does not publish it, so a Phoenix link alone would be dead
  for a portfolio visitor or recruiter, the people the live demo is for. The app already shows an **Agent timeline**
  under the tutor chat (per turn: total time, LLM calls, tokens, cost, cache rate, the graph nodes that ran, and the
  tool calls in lanes). Growing that into a full trace view puts the trace in front of visitors with nothing new to
  host; the owner also gets a one-click jump to the same trace in Phoenix.
- **Space cleanup.** The live demo on request replaces the Hugging Face Space. The owner said "We don't need gradio
  anymore" and asked for both the repo code and the live Space to go. The owner deletes the live Space on
  huggingface.co; this change removes everything for it from the repo. It also unblocks the later MCP 2 / stateless
  MCP upgrade (a separate design), since `gradio[mcp]` was what forced `mcp<2`.

## Approaches considered (trace links)

1. **Grow the in-app timeline into a trace view, plus an owner-only Phoenix link. Picked.** Works for visitors, no new
   service, builds on the existing panel and the `done` event's trace summary.
2. Expose Phoenix through the demo behind the visitor pass. Rejected: Phoenix runs with auth off, so a visitor could
   read every stored trace, delete projects and use the playground; an admin tool on the public internet.
3. Send traces to Arize's hosted Phoenix. Rejected: viewing needs a Phoenix login, so visitors still could not open
   the links, and trace data would leave the laptop.

## Design: trace view

- **Where:** each turn row in the Agent timeline (`web/src/tutor/Timeline.tsx`). Expanding a turn keeps today's
  summary line and adds a **waterfall**: one row per span in start order, a bar positioned by `start_ms` and sized by
  `duration_ms` on the turn's time axis, the span's kind (node, llm, tool, cache, retrieval, ...) and name. Spans with
  status `error`, or tool spans that were refused, are marked.
- **Span details:** a row expands to the span's recorded attributes, as they already arrive in the `done` event
  (redacted server-side by `redact_obj`): for example model and token counts on LLM spans, `args` / `ok` /
  `latency_ms` / `refused` / `reason` on tool spans, `hit` on cache spans, `error` on failed spans. Shown as a small
  key/value list, values as plain text (never HTML).
- **Correction to what was said in chat:** the trace does not record tool *outputs* or LLM prompts/completions, so
  the view cannot show them. Recording them is out of scope (size, and they may hold learner text).
- **Phoenix link (owner only):**
  - Each `Trace` gets a 32-hex OpenTelemetry trace id (`otel_trace_id`), created with the trace. `export_trace`
    starts the root span under that trace id, so the id is known when the `done` event is sent, independent of
    export timing. The short `trace_id` (12 hex, `x-trace-id` header, logs) is unchanged.
  - A new setting `PHOENIX_UI_URL` (unset by default). When set, the trace summary carries
    `phoenix_url = <PHOENIX_UI_URL>/redirects/traces/<otel_trace_id>` (Phoenix's documented shareable-URL route) and
    the turn row shows "Open in Phoenix". `compose.yaml` sets it to `http://127.0.0.1:6006` for the owner's stack.
  - **Demo mode never emits it**, whatever the setting, so a visitor never sees a link that points at the owner's
    loopback address.
- **Scope:** tutor and Q&A chat turns (the turns the timeline already shows). Not ingestion jobs, and not
  persisting the timeline across page reloads (both unchanged from today).

## Design: Space cleanup

- Delete `app.py` (Gradio mount, ZeroGPU shim), `deploy_to_hf.py`, and `backend/tests/test_deploy_isolation.py`.
- `requirements.txt`: drop `gradio` and `spaces`; reword the header comment (no longer "for the Hugging Face Space").
  The `fastmcp>=3.4,<4` pin stays until the MCP upgrade, with its comment updated to say why it now remains.
- `README.md`: remove the HF front matter (`sdk: gradio`, `app_file: app.py`, ...), the "Live demo" Space link (point
  to the portfolio's live demo page instead), the Gradio-SDK / ZeroGPU deployment section, the `.hf.space/mcp/`
  client example (use the local stack's URL), and `app.py` in the project layout. The "Debugging production
  deployments" bullet stays as history but no longer implies the Space is live.
- Comments that justify a choice by `deploy_to_hf.py` uploading the repo (`NOTES_DIR` outside the repo, `.env.example`,
  `compose.yaml`, docs) keep the choice and drop the Space reason. `docs/platform/running-locally.md` hosting notes
  drop the "must stay on ZeroGPU" line. Historical design docs and plans under `docs/superpowers/` are not edited.
- Remove the `space` git remote.
- The owner's memory note about the ZeroGPU constraint is retired after this lands.

## Constraints

- Tests first for the new behaviour (backend: otel id and `phoenix_url` presence/absence incl. demo mode; web:
  waterfall rows, details, link shown only when present). Existing suites stay green (backend pytest, web unit tests,
  Playwright E2E for the tutor timeline if it covers it).
- No push without the owner's yes. Never `git push space main` (the remote is being removed anyway).
- `backend/.env` is never read or printed.

## Left to the builder

Waterfall styling (reuse existing CSS variables and the badge style), how attribute keys are ordered, and the exact
README wording.

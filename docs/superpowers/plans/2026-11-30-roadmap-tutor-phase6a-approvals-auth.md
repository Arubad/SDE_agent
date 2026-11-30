# Roadmap Tutor Phase 6a: Approval Records and OAuth for Public-Mode MCP — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the Phase 5 follow-ups. Then build two things:
- a durable record of every approval decision, with an Approvals page;
- OAuth 2.1 scoped tokens in place of the passcode Bearer on the own MCP servers in public mode.

**Architecture:**
- **Approvals:**
  - The tutor runtime writes an `approvals` row when an approval interrupt reaches the stream.
  - It checks that row on resume.
  - It marks the row abandoned or expired when the card can no longer be answered.
  - A retention step expires stale rows.
  - A small API and a hash-routed page list the rows.
- **OAuth:**
  - The API becomes the authorization server, using the `mcp` 1.x SDK's `create_auth_routes` handlers.
  - Those handlers sit on a Postgres-backed `OAuthAuthorizationServerProvider`.
  - Clients are identified by Client ID Metadata Documents (CIMD).
  - The login and consent page is server-rendered, and the login is the passcode.
  - `McpGuard` checks opaque, hashed, audience-bound tokens.
  - `McpGuard` also enforces a per-tool scope table, at the HTTP level.

**Tech Stack:**
- Backend: FastAPI, SQLAlchemy 2 and Alembic on Postgres, LangGraph, `mcp` 1.30 and `fastmcp` 3.4.11.
- Web: React 19, Vite, TypeScript and vitest.

**Spec:** `docs/superpowers/specs/2026-11-19-roadmap-tutor-design.md`. Read "Phase 6 amendments" (A1, A3), "Phase 5 amendments → Phase 5 follow-ups for Phase 6", "Phase 4 amendments" (R5, R10, R13) and "Security".

**Phase 6 is split into three plans**, each written after the previous one merges:
- **6a (this plan):** A1, A3 and the Phase 5 follow-ups.
- **6b:** the evals:
  - tutor, memory, routing and cost;
  - the D12 answer cache;
  - A2, the Promptfoo red team, which checks approval records from this plan;
  - fault scenarios and judge calibration.
- **6c:** the agent timeline polish and the README rewrite, which reports 6b's numbers.

## Decisions this plan makes where the spec is silent (Task 7 copies them into the spec)

- **P1:**
  - A card abandoned by a text or action turn (R5) gets `status='expired'` and `outcome={"reason": "abandoned"}`.
  - A row expired by age gets `outcome={"reason": "timeout"}`.
  - The spec's four statuses therefore stay as they are.
- **P2:**
  - `source` is `ask_tool` when the card payload has a `"tool"` key. These are the researcher's `ingest.create_roadmap` and `ingest.approve_roadmap` cards. A gateway `ask` tool only ever reaches the learner through them.
  - Otherwise `source` is `replan`.
  - `agent` is `researcher` for `create_roadmap` and `approve_roadmap`, `planner` for `replace_plan`, and `tutor` for anything else.
- **P3:** Resuming a card whose row is no longer `pending` (decided, expired or abandoned) is refused with the new `ApprovalClosed`, which the turn route maps to 409. The checkpoint is left untouched. The learner's next text turn abandons the card (R5).
- **P4:** The own `web` server (`search`, `fetch`) gets a fifth scope, `web:read`. The spec's four scopes leave it out, which would make it either open to every token or unreachable. Ingestion's read tools (`ingestion_status`, `wait_for_ingestion`, `ingestion_report`) fall under `kb:read`.
- **P5:**
  - Clients are identified by CIMD only. Dynamic client registration is off.
  - `resource` (RFC 8707) is required on `/authorize`, and it must be one of the four MCP server URLs. Each token is valid for exactly that server.
  - When a client requests no scope, it gets only that server's base scope (see `SERVER_SCOPE`).
- **P6:**
  - Public mode now needs `PUBLIC_BASE_URL`, an `https://` origin with no path, to build the issuer and resource URLs.
  - The passcode Bearer on `/mcp/*` is removed. `/api/*` keeps `X-Access-Code`.
- **P7:**
  - Lifetimes: authorization codes 300 s, pending consent requests 600 s, access tokens 3600 s, refresh tokens 30 days.
  - A refresh token rotates on every use.
  - Presenting a rotated-out refresh token revokes the whole grant (reuse detection).

## Global Constraints

- Never read or print `backend/.env`. Never run `docker compose config` without `-q`.
- Do not modify these HF Space files: `app.py`, `deploy_to_hf.py`, `requirements.txt`, `backend/server.py`, `backend/mcp_server.py` and `backend/agent/*`. Calling `backend.agent.access.check_passcode(code, ip)` is allowed; editing it is not.
- Never modify `backend/tutor/tests/fixtures/roadmaps/kubernetes.txt`. Never write to or migrate the `postgres` DB outside test fixtures.
- Pins stay at `fastmcp>=3.4,<4` and `mcp<2`, with no new Python dependency. If one is unavoidable, it goes in `requirements-platform.txt`, never `requirements.txt`.
- Migrations: `0012_approvals.py` (revises `0011`), then `0013_oauth.py` (revises `0012`), written in the style of `0008_tutor.py` (`op.create_table` with `sa.*`, `postgresql.UUID`/`JSONB`, named CHECK constraints, explicit indexes).
- Learner text stored or logged goes through `backend.core.redact.redact` / `redact_obj`. Never log a token, code, passcode or exception message that might carry one; log the exception type only.
- Every token, code and consent-request id is `secrets.token_urlsafe(32)`. Only `sha256(value).hexdigest()` is stored.
- Tests:
  - Backend: `DATABASE_URL=postgresql+psycopg://tutor:tutor@127.0.0.1:5432/postgres REQUIRE_DB=1 backend/venv/bin/python -m pytest backend/tutor -q`, plus `backend/venv/bin/python -m pytest backend/tests -q`. The throwaway DB is `docker run -d --rm --name tutor-pg -p 127.0.0.1:5432:5432 -e POSTGRES_USER=tutor -e POSTGRES_PASSWORD=tutor -e POSTGRES_DB=tutor pgvector/pgvector:pg16`.
  - Web: `cd web && npx vitest run && npm run build`.
  - Output must be pristine (no warnings).
- Each commit message ends with a blank line, then:
  - `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  - `Claude-Session: https://claude.ai/code/session_012CjL2SfMh9e3KnGiD6H8Xc`
- User-facing copy is plain and second person, with no jargon. Reuse the existing CSS classes (`card`, `stack`, `muted`, `small`, `error`, `secondary`, `roadmaps`, `page-title`).

## Review Focus

1. **Two tabs, one card.** The card is approved in tab A, then tab B also clicks Approve. Expected: B gets 409 "already answered" and the tool does not run twice. → `test_resume_of_decided_card_is_409` (Task 3).
2. **Resume replays the node.** LangGraph re-executes the interrupting node on resume, which re-raises the same card id. Expected: one row, with its status never reset to `pending`. → `test_record_pending_is_idempotent_and_never_reopens` (Task 3).
3. **A stolen refresh token replayed after rotation.** Expected: the whole grant is revoked, so the attacker's and the client's tokens both stop working. → `test_refresh_reuse_revokes_grant` (Task 5).
4. **A token for `/mcp/knowledge` presented at `/mcp/learner`.** Expected: 401 with a `resource_metadata` challenge, never a call. → `test_token_audience_is_one_server` (Task 7).
5. **The consent page framed by another site, or brute-forced.** Expected: `X-Frame-Options: DENY` and `frame-ancestors 'none'`, and 429 after 5 wrong passcodes (the existing lockout). → `test_consent_page_headers_and_lockout` (Task 6).

---

### Task 1: Notes export follow-ups

**Files:**
- Modify: `backend/tutor/exports/notes.py`, `backend/tutor/tutor_api.py:327-350`
- Test: `backend/tutor/tests/test_notes_export.py` (or the existing notes test module: use whichever file already tests `write_notes` and `render_notes`)

**Interfaces:**
- Produces: `class NoApprovedSpec(Exception)` in `notes.py`, raised by `_load` instead of `ValueError`.

- [ ] **Step 1: Write the failing tests**
  - `test_no_spec_raises_no_approved_spec`: `render_notes` on a roadmap with an empty spec raises `notes.NoApprovedSpec`, and `NoApprovedSpec` is not a `ValueError` subclass.
  - `test_notes_routes_map_only_no_spec_to_409`:
    - `POST /notes` and `GET /notes.zip` on a roadmap with no spec answer 409 with `NO_SPEC`.
    - With `notes.render_notes` monkeypatched to raise `ValueError("boom")`, `GET /notes.zip` answers 500. Use `TestClient(..., raise_server_exceptions=False)`.
  - `test_frontmatter_title_is_not_body_escaped`: given a session titled `a <b> [[c]]`, the frontmatter line is `title: "a <b> [[c]]"`, while the body heading is `# a &lt;b&gt; \[\[c\]\]`.
  - `test_resource_url_control_chars_are_percent_encoded`: `_md_url("https://x.example/a\tb\nc\x7f<d>")` equals `"https://x.example/a%09b%0Ac%7F%3Cd%3E"`. This adds to the existing space and parenthesis encoding.
  - `test_symlinked_note_is_skipped_not_fatal`: after a first `write_notes`, replace one written note with a symlink to a file outside the root. A second `write_notes` with changed content:
    - returns normally with `skipped >= 1`;
    - leaves the outside file's bytes unchanged;
    - still writes the other changed notes.
  - `test_rel_escaping_the_folder_still_raises`: `write_notes(root, slug, {"../x.md": "y"})` raises `OSError`.

- [ ] **Step 2: Run the tests and confirm they fail**
  - Run: `… -m pytest backend/tutor/tests/test_notes_export.py -q`
  - Expected: the new tests fail.

- [ ] **Step 3: Implement the changes**
  - **Frontmatter:** add `_plain(value) -> str`, which redacts and collapses to one line with no escaping. Use it for every frontmatter value (session, skill and hub titles).
  - **URLs:** in `_md_url`, percent-encode every char in `\x00-\x20`, `\x7f`, `<`, `>`, `(` and `)` as `%XX` (uppercase hex).
  - **Symlinks in `write_notes`:**
    - Raise `OSError` only when `_inside(base, target.parent)` is false. That keeps the folder-escape guard.
    - A `target` that `is_symlink()`, or whose resolved path is outside `base`, is added to `left_alone`.
    - Check `left_alone` before any containment check.
  - **Routes:** `tutor_api` catches `notes.NoApprovedSpec` (not `ValueError`) at the three notes call sites.

- [ ] **Step 4: Run the notes tests and the whole backend suite**
  - Expected: everything passes, with no warnings.

- [ ] **Step 5: Commit** with the message `Notes: own exception for a missing spec, plain frontmatter, encoded control chars, symlinked notes skipped`.

### Task 2: Heartbeat guard, Whisper tests and the Exports panel reset

**Files:**
- Modify: `backend/tutor/jobs/worker.py:146-170`, `web/src/Exports.tsx`
- Test: `backend/tutor/tests/test_queue.py:448-466`, `backend/tutor/tests/test_video.py`, `web/src/Exports.test.tsx`

**Interfaces:** none new. `run_one(..., heartbeat_s=...)` with `heartbeat_s <= 0` now means no heartbeat.

- [ ] **Step 1: Write the failing tests**
  - `test_heartbeat_disabled_when_not_positive`, parametrized over `[0, -1]`:
    - use `_counting_heartbeat` to count calls;
    - the handler sleeps 0.1 s;
    - assert `calls == []`, and that no `job-heartbeat-*` thread exists during or after the run.
  - **Strengthen `test_heartbeat_stops_after_handler`:**
    - the `boom` handler waits for one new beat (a second `reached` event) before raising, which proves the failure path had a live heartbeat;
    - after each `run_one` returns, `len(calls)` stays the same across a `0.1` s wait;
    - and `n >= 1`.
  - `test_whisper_model_is_cached_per_name`:
    - with a fake `faster_whisper` whose `WhisperModel` counts constructions, `_whisper_model("base")` twice builds once;
    - `_whisper_model("small")` builds a second model.
  - `test_whisper_runs_one_at_a_time`:
    - two threads call `whisper_transcribe` with fakes;
    - the fake `transcribe` records the number running at once (a counter guarded by a lock, plus a 0.05 s sleep);
    - assert the maximum is 1.
  - `test_whisper_failure_cleans_up_and_releases`:
    - the fake model's `transcribe` raises `RuntimeError`;
    - the call raises;
    - the downloaded audio file and its temp dir are gone;
    - `video._WHISPER_SEM.acquire(blocking=False)` is True, then release it.
  - **Exports (vitest), `it("shows a message and busy state only for the roadmap they belong to")`.** The web tests render with `renderToStaticMarkup` and have no DOM, so test a pure helper:
    - `forSlug({slug: "a", value: X}, "a")` returns `X`;
    - `forSlug({slug: "a", value: X}, "b")` returns `null`;
    - `forSlug(null, "a")` returns `null`.

- [ ] **Step 2: Run the tests and confirm the new ones fail**

- [ ] **Step 3: Implement the changes**
  - **`run_one`:** start the heartbeat thread only when `heartbeat_s > 0`, and make the `stop`/`join` paths tolerate no thread.
  - **`Exports.tsx`:**
    - export `forSlug<T>(tagged: {slug: string; value: T} | null, slug: string): T | null`;
    - keep `busy` and `message` as `{slug, value}`, tagged with the slug the action started for;
    - read both through `forSlug(…, slug)`.
    - A request still running from roadmap A then neither disables B's buttons nor shows its message on B.
  - **Whisper:** no code change unless a test exposes a bug.

- [ ] **Step 4: Run the full backend and web suites.** Expected: all pass.

- [ ] **Step 5: Commit** with the message `Heartbeat off when heartbeat_s <= 0, stronger heartbeat and Whisper tests, Exports panel resets per roadmap`.

### Task 3: The approvals table and the runtime hooks

**Files:**
- Create: `backend/tutor/migrations/versions/0012_approvals.py`, `backend/tutor/tutor/approvals.py`
- Modify:
  - `backend/tutor/models.py` (add `Approval`);
  - `backend/tutor/tutor/runtime.py` (`run_turn`, `_check_resume`, `state`, the new `ApprovalClosed`);
  - `backend/tutor/tutor/retention.py` (`run_forever` steps);
  - `backend/tutor/tutor_api.py:215-230` (map `ApprovalClosed` → 409).
- Test: `backend/tutor/tests/test_approvals.py`

**Interfaces:**
- **Produces, the table `approvals`:**

  | Column | Definition |
  |---|---|
  | `id` | `String(32)` primary key, the card id |
  | `session_id` | UUID, FK `tutor_sessions.id ON DELETE CASCADE`, indexed |
  | `roadmap_id` | UUID, FK `roadmaps.id ON DELETE CASCADE`, indexed |
  | `source` | text, CHECK `ck_approvals_source` in `('ask_tool','replan')` |
  | `agent` | text |
  | `action` | text |
  | `tool` | text, nullable |
  | `summary` | text |
  | `payload` | JSONB |
  | `payload_sha256` | `String(64)` |
  | `status` | text, default `'pending'`, CHECK `ck_approvals_status` in `('pending','approved','declined','expired')` |
  | `created_at` | timestamptz, default `now()` |
  | `decided_at` | timestamptz, nullable |
  | `expires_at` | timestamptz |
  | `outcome` | JSONB, nullable |

  Add the index `ix_approvals_status_created` on `(status, created_at)`.
- **Produces, in `backend/tutor/tutor/approvals.py`:**
  - `EXPIRY_S = 86400`
  - `payload_sha256(payload) -> str`: sha256 of `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`, UTF-8 encoded.
  - `record_pending(engine, session_id: uuid.UUID, card: dict) -> dict`:
    - `INSERT … ON CONFLICT (id) DO NOTHING`;
    - `roadmap_id` is taken from the session row, `payload` is `redact_obj(card["payload"])`, and the hash is taken over the unredacted `card["payload"]`;
    - `expires_at = now() + EXPIRY_S` (DB time);
    - returns the stored row as `{"id","status","expires_at": datetime}`.
  - `class ApprovalClosed(Exception)`, with `.status: str` and `.card_id: str`.
  - `claim_decision(engine, card_id: str, payload_hash: str, approved: bool) -> None`. In one transaction:
    - lock the row (`FOR UPDATE`);
    - if it is pending and past `expires_at`, set `expired` with `outcome={"reason":"timeout"}` and raise `ApprovalClosed("expired")`;
    - if it is not pending, raise `ApprovalClosed(status)`;
    - if the hash differs, raise `ValueError("payload changed")`;
    - otherwise set `status = 'approved' | 'declined'` and `decided_at = now()`.
  - `record_outcome(engine, card_id: str, outcome: dict) -> None`
  - `abandon(engine, card_id: str) -> None`: a pending row becomes `expired`, with `outcome={"reason":"abandoned"}`.
  - `expire_due(engine) -> int`: every pending row past `expires_at` becomes `expired` with `outcome={"reason":"timeout"}`. Returns the count.
  - `agent_for(action: str) -> str` and `source_for(payload) -> str`, per P2.
- **Produces, in `runtime.py`:**
  - `ApprovalClosed` is re-exported. `tutor_api` maps it to 409 with the message `"This approval was already answered or has expired. Send a message to carry on."`
  - The SSE `interrupt` event for an approval card becomes `{"type": "interrupt", "value": card, "expires_at": "<ISO 8601 UTC>"}`.
  - `state()["approval"]` is `{"status", "expires_at"}` when `pending` is an approval card, and `None` otherwise.

- [ ] **Step 1: Write the failing tests** (DB tests: the `engine` fixture; drive turns with `tutor_helpers.make_runtime` and the researcher script from `test_tutor_researcher.py`)
  - `test_card_raised_writes_pending_row`:
    - after `_to_first_card`, one row exists with `status == "pending"`, `source == "ask_tool"`, `agent == "researcher"`, `action == "create_roadmap"`, `tool == "ingest.create_roadmap"`;
    - `payload_sha256 == approvals.payload_sha256(card["payload"])`;
    - `expires_at - created_at == timedelta(seconds=86400)`;
    - the yielded interrupt event has an `expires_at` string.
  - `test_record_pending_is_idempotent_and_never_reopens`: call `record_pending` twice for the same card, then `claim_decision(... approved=True)`, then `record_pending` again. There is still one row, and its status is `approved`.
  - `test_approve_and_decline_are_recorded_with_outcome`:
    - approving card 1 sets `status == "approved"` with `decided_at` set;
    - after the turn, `outcome == {"status": "completed"}`;
    - declining sets `declined`.
  - `test_resume_of_decided_card_is_409`:
    - resume the same card twice through `POST /api/sessions/{id}/turn`;
    - the second answers 409 with the message above;
    - the ingestion tool was called exactly once (check `FakeGateway`'s recorded calls).
  - `test_expired_card_refuses_resume`:
    - set the row's `expires_at` to `now() - 1 s`;
    - the resume is refused with `ApprovalClosed`, mapped to 409;
    - the row becomes `expired` with `outcome == {"reason": "timeout"}`;
    - `pending(sid)` is unchanged.
  - `test_text_turn_abandons_pending_card`: a text turn while card 1 is pending leaves that row `expired` with `{"reason": "abandoned"}`.
  - `test_replan_card_is_recorded`: drive the planner's replan interrupt the way `test_tutor_planner.py` does. The row has `source == "replan"`, `agent == "planner"` and `action == "replace_plan"`.
  - `test_expire_due_and_retention_step`: two pending rows, one past due. `expire_due` returns 1, and the `run_forever` step list includes `"expire-approvals"`. Assert by running one loop iteration with `every_s` patched and the task cancelled.
  - `test_rows_go_with_their_session`: `DELETE /api/sessions/{id}` on an ended session removes its approval rows.
  - `test_payload_is_redacted_but_hash_is_of_shown_payload`: the card payload includes an email address. The stored `payload` has it redacted, and the hash equals `payload_sha256` of the unredacted card payload.

- [ ] **Step 2: Run the tests and confirm they fail**

- [ ] **Step 3: Implement the migration and model, `approvals.py`, and the runtime hooks**
  - **In `run_turn`, resume path:** when `_check_resume` has passed and the pending card is `kind == "approval"`, call `claim_decision` (via `asyncio.to_thread`) before building the `Command`. A hash mismatch becomes `BadResume`.
  - **In `run_turn`, text or action path:** if `await self.pending(...)` is an approval card, call `abandon` first.
  - **While streaming:** when an `interrupt` event's value is an approval card, `record_pending` it, then yield the event with `expires_at`.
  - **After the stream:** if the turn resumed an approval card, call `record_outcome`. Use `{"status": "completed"}`, `{"status": "error", "message": <the error event's message>}` when an `error` event was yielded, or `{"status": "interrupted"}` when the run ended on another interrupt.
  - **Retention:** add `("expire-approvals", lambda: asyncio.to_thread(approvals.expire_due, engine))` to the step list.
  - **Update the `runtime.py` module docstring:** add one bullet on approval records.

- [ ] **Step 4: Run the full backend suite.** Expected: all pass, including the existing researcher and planner tests unchanged.

- [ ] **Step 5: Commit** with the message `Approvals: a durable record per approval card (pending, decided, expired), checked on resume, swept by retention`.

### Task 4: The Approvals API, the Approvals page and the card

**Files:**
- Create: `backend/tutor/approvals_api.py`, `web/src/Approvals.tsx`, `web/src/approvalsApi.ts`, `web/src/Approvals.test.tsx`, `web/src/tutor/ApprovalCard.test.tsx`
- Modify:
  - `backend/tutor/api.py:415` (`include_router`, before the SPA catch-all);
  - `web/src/App.tsx:154-292` (`APPROVALS_HASH = "#/approvals"`, state, nav link, page branch);
  - `web/src/tutor/ApprovalCard.tsx`, `web/src/tutor/Tutor.tsx:274`, `web/src/tutor/chat.ts:75`;
  - `docs/platform/tutor.md` (an "Approvals" section).
- Test: `backend/tutor/tests/test_approvals_api.py`

**Interfaces:**
- **Consumes:** the `approvals` table, `state()["approval"]`, and the interrupt event's `expires_at` (Task 3).
- **Produces, `GET /api/approvals?status=<pending|approved|declined|expired>&roadmap=<slug>&limit=<1..200, default 50>`:**
  - The response is `{"approvals": [Item], "pending_count": int}`, newest first.
  - Each `Item` is `{id, session_id, roadmap, roadmap_title, source, agent, action, tool, summary, payload, payload_sha256, status, created_at, decided_at, expires_at, outcome}`. All times are ISO 8601 UTC.
  - An unknown `status` returns 422. An unknown roadmap returns `{"approvals": [], "pending_count": <global>}`.
  - `pending_count` counts pending rows that are not yet past `expires_at`, across all roadmaps.
- **Produces, web:**
  - `listApprovals(q: {status?: string; roadmap?: string; limit?: number}): Promise<ApprovalsPage>` in `approvalsApi.ts`, using `request<T>` from `./api`.
  - `ApprovalInterrupt` gains `expiresAt?: string`.
  - `ApprovalCard` takes an extra prop `expiresAt?: string`.

- [ ] **Step 1: Write the failing tests**
  - **Backend:**
    - `test_list_filters_and_orders`;
    - `test_pending_count_ignores_overdue`;
    - `test_bad_status_422`;
    - `test_public_mode_requires_passcode`: uses the existing `X-Access-Code` pattern from `test_api_mcp.py:111`.
  - **`ApprovalCard.test.tsx`:**
    - the raw payload `<details>` renders with `open`;
    - with `expiresAt` in the past, it shows `This approval expired` and both buttons are `disabled`;
    - with a future `expiresAt`, it shows `Expires` followed by the local time.
  - **`Approvals.test.tsx`.** The web tests are static, so this tests an exported pure view and a loader:
    - `ApprovalsList({page})`:
      - lists the summaries;
      - a pending item links to `#/roadmaps/<slug>` with the text `Open in the tutor`;
      - the payload `<pre>` holds the JSON;
      - an empty page shows `No approvals yet.`;
    - `loadApprovals(q)`, with `listApprovals` mocked:
      - returns the page;
      - rethrows an auth error, so the page can pass it to `onUnauthorized`;
      - turns other errors into `{error: message}`.

- [ ] **Step 2: Run the tests and confirm they fail**

- [ ] **Step 3: Implement**
  - **`App.tsx` nav link:** the text is `Approvals` plus ` (n)` when `pending_count > 0`. Fetch it once on load and again on each `hashchange`.
  - **Page filters:** a status `<select>` (All, Pending, Approved, Declined, Expired) and a roadmap `<select>` filled from the existing roadmap list.
  - **`Tutor.tsx`:** pass `expiresAt` from the interrupt event, or from `session.approval.expires_at` after a reload.
  - **`docs/platform/tutor.md`:** write the Approvals section.

- [ ] **Step 4: Run the full backend and web suites, and the build.** Expected: all pass.

- [ ] **Step 5: Commit** with the message `Approvals page and API; the approval card shows its payload and expiry`.

### Task 5: The OAuth store, scopes and settings

**Files:**
- Create:
  - `backend/tutor/migrations/versions/0013_oauth.py`;
  - `backend/tutor/oauth/__init__.py`, `backend/tutor/oauth/scopes.py`, `backend/tutor/oauth/store.py`.
- Modify:
  - `backend/tutor/models.py`;
  - `backend/tutor/settings.py` (`public_base_url: str | None = None` from `PUBLIC_BASE_URL`, validated per P6);
  - `backend/.env.example`.
- Test: `backend/tutor/tests/test_oauth_store.py`, `backend/tutor/tests/test_settings.py`

**Interfaces:**
- **Produces, `scopes.py`:**
  - `SCOPES = ("kb:read", "learner:read", "learner:write", "ingest:write", "web:read")`
  - `SERVER_SCOPE = {"knowledge": "kb:read", "learner": "learner:read", "ingestion": "kb:read", "web": "web:read"}`
  - `TOOL_SCOPES: dict[str, dict[str, str]]` gives every tool of every own server its scope:
    - every knowledge tool: `kb:read`;
    - learner: `recall`, `list_facts` and `get_progress` are `learner:read`; `remember`, `forget` and `set_mastery` are `learner:write`;
    - ingestion: `create_roadmap` and `approve_roadmap` are `ingest:write`; the other three are `kb:read`;
    - web: `search` and `fetch` are `web:read`.
  - `resource_url(base: str, server: str) -> str` returns `f"{base}/mcp/{server}"`.
  - `server_for_resource(base: str, resource: str) -> str | None` ignores a trailing slash.
- **Produces, the tables** (all with an FK to `oauth_grants.id ON DELETE CASCADE`, where they have one):
  - `oauth_requests`: `id_hash` PK, `client_id`, `client_name`, `params` (JSONB: `redirect_uri`, `redirect_uri_provided_explicitly`, `code_challenge`, `state`, `scopes`, `resource`), `expires_at`.
  - `oauth_grants`: `id` UUID PK, `client_id`, `client_name`, `resource`, `scopes` (JSONB list), `created_at`, `last_used_at`, `revoked_at`.
  - `oauth_codes`: `code_hash` PK, `grant_id`, `code_challenge`, `redirect_uri`, `redirect_uri_explicit`, `expires_at`, `used_at`.
  - `oauth_tokens`: `token_hash` PK, `grant_id`, `kind` CHECK in `('access','refresh')`, `expires_at`, `revoked_at`. Index `ix_oauth_tokens_grant` on `grant_id`.
- **Produces, `store.py`.** Plain functions taking `engine`; every secret is returned once and stored hashed.
  - `create_request(engine, client_id, client_name, params: dict) -> str` (returns the raw id; TTL 600 s)
  - `take_request(engine, raw_id) -> dict | None` (single use: deletes the row; None if it is missing or expired)
  - `create_grant(engine, client_id, client_name, resource, scopes) -> uuid.UUID`
  - `issue_code(engine, grant_id, code_challenge, redirect_uri, redirect_uri_explicit) -> str` (TTL 300 s)
  - `load_code(engine, raw) -> dict | None` (None if it is used, expired or its grant is revoked)
  - `exchange_code(engine, raw) -> dict`: marks the code used, issues access (3600 s) and refresh (30 days) tokens, and returns `{"access_token","refresh_token","expires_in","scopes","resource","grant_id"}`.
  - `rotate_refresh(engine, raw) -> dict | None`. A valid refresh token is revoked and a new pair is issued (same return shape). If the token is already revoked, the whole grant is revoked and the function returns None.
  - `verify_access(engine, raw) -> dict | None`: returns `{"grant_id","client_id","scopes","resource","expires_at"}`, or None if the token is unknown, expired, revoked or its grant is revoked. It also stamps `last_used_at`, at most once a minute.
  - `revoke_token(engine, raw) -> None`
  - `list_grants(engine) -> list[dict]` (active grants only)
  - `revoke_grant(engine, grant_id) -> bool`

- [ ] **Step 1: Write the failing tests**
  - `test_tool_scopes_cover_every_tool`: build the own servers the way `test_mcp_http.py` does. For each server, `set(TOOL_SCOPES[name]) == {t.name for t in await server.list_tools()}`, and every value is in `SCOPES`.
  - `test_only_hashes_are_stored`: after `exchange_code`, no column of any `oauth_*` row contains the raw access token, refresh token or code.
  - `test_code_single_use_and_expiry`
  - `test_refresh_rotates`
  - `test_refresh_reuse_revokes_grant`:
    - rotate once;
    - present the old refresh token: the result is None;
    - `verify_access` of the newest access token is None;
    - `list_grants` no longer lists the grant.
  - `test_revoke_grant_kills_tokens`
  - `test_request_is_single_use_and_expires`
  - **Settings tests:**
    - `PUBLIC_MODE=true` without `PUBLIC_BASE_URL` raises `SettingsError("PUBLIC_MODE=true requires PUBLIC_BASE_URL (https://your-host, no path)")`;
    - `http://x`, `https://x/path` and `https://x?q` are rejected;
    - `https://tutor.example.com` (trailing `/` stripped) is accepted.

- [ ] **Step 2: Run the tests and confirm they fail**

- [ ] **Step 3: Implement**
  - Compare raw values with `hmac.compare_digest` only where the DB lookup is not by hash.
  - Add `PUBLIC_BASE_URL` to `.env.example` with a one-line comment.

- [ ] **Step 4: Run the full backend suite.** Expected: all pass.

- [ ] **Step 5: Commit** with the message `OAuth: scopes per tool, hashed grant/code/token store, PUBLIC_BASE_URL`.

### Task 6: The authorization server — routes, CIMD clients, consent

**Files:**
- Create: `backend/tutor/oauth/provider.py`, `backend/tutor/oauth/routes.py`, `backend/tutor/oauth/consent.py` (renders the HTML page)
- Modify: `backend/tutor/api.py` (in public mode only, add the routes before the SPA catch-all; the SPA's 404 list gains `oauth` and `.well-known`)
- Test: `backend/tutor/tests/test_oauth_flow.py`

**Interfaces:**
- **Consumes:** `store.*`, `scopes.*` and `settings.public_base_url` (Task 5), and `access.check_passcode`. `api._lockout_key` is passed in as `lockout_key`.
- **Produces:**
  - `class TutorOAuthProvider` implements `mcp.server.auth.provider.OAuthAuthorizationServerProvider`. Its constructor is `TutorOAuthProvider(engine, base_url: str, fetch_client: Callable[[str], Awaitable[dict]] | None = None)`. `fetch_client` defaults to fastmcp's `CIMDFetcher` and returns the document as a dict.
  - `get_client(client_id)`:
    - only an `https://` client id with a path counts as CIMD;
    - the document's `client_id` must equal the URL;
    - it returns `OAuthClientInformationFull(client_id=url, client_name=…, redirect_uris=doc["redirect_uris"], token_endpoint_auth_method="none", grant_types=["authorization_code","refresh_token"], response_types=["code"], scope=" ".join(SCOPES))`;
    - documents are cached for 300 s;
    - any fetch or validation failure returns `None`.
  - `register_client` raises `NotImplementedError` (DCR is off).
  - `authorize(client, params)`:
    - `params.resource` must map through `server_for_resource`; otherwise raise `AuthorizeError("invalid_request", "resource must be one of this server's MCP URLs")`;
    - scopes are `params.scopes`, or `[SERVER_SCOPE[server]]` when none is given;
    - stores the request with `create_request`;
    - returns `f"{base}/oauth/consent?request={raw_id}"`.
  - `load_authorization_code`, `exchange_authorization_code`, `load_refresh_token`, `exchange_refresh_token`, `load_access_token` and `revoke_token` delegate to `store`:
    - `exchange_refresh_token` refuses scopes outside the grant's;
    - `OAuthToken` has `token_type="Bearer"`, `expires_in=3600` and `scope=" ".join(scopes)`.
  - `oauth_routes(engine, settings, lockout_key) -> list[BaseRoute]` returns:
    - the SDK's `create_auth_routes(provider, issuer_url=base, client_registration_options=ClientRegistrationOptions(enabled=False), revocation_options=RevocationOptions(enabled=True))`, minus its metadata route;
    - our `GET /.well-known/oauth-authorization-server`: the SDK metadata plus `"client_id_metadata_document_supported": true` and `scopes_supported: SCOPES`;
    - `GET /oauth/consent?request=` and `POST /oauth/consent` (form fields `request`, `passcode`, `decision=allow|deny`).
- **Consent page:**
  - It lists the client name, the client id URL's host, the target server, and each requested scope with a plain description. Example: `learner:write` → "Change what the tutor remembers about you and your mastery".
  - It has a passcode field and Allow/Deny buttons.
  - Response headers: `X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'`, and `Cache-Control: no-store`.
  - A missing or expired request returns a 400 page: "This sign-in link expired. Start again from your MCP client."
- **On POST:**
  - The request is taken with `take_request` at the start of every POST, so it is single use. A wrong passcode re-creates it and re-renders the page with "Wrong passcode", status 401.
  - `TooManyAttempts` returns 429 with its message.
  - `deny` redirects to `redirect_uri?error=access_denied&state=…`.
  - `allow` calls `create_grant` and `issue_code`, then redirects 302 to `redirect_uri?code=…&state=…`.

- [ ] **Step 1: Write the failing tests**
  - **Setup:** use the `engine` fixture, `public_mode=True`, `public_base_url="https://tutor.example.com"`, `TestClient(app, base_url="https://tutor.example.com")`, `config.PREMIUM_PASSCODE` monkeypatched, and a fake `fetch_client` returning a CIMD document for `https://client.example/meta.json` with `redirect_uris=["https://client.example/cb"]`.
  - `test_metadata_documents`:
    - `/.well-known/oauth-authorization-server` has `issuer == "https://tutor.example.com"`, `code_challenge_methods_supported == ["S256"]`, `client_id_metadata_document_supported is True`, `"registration_endpoint" not in` it, and `scopes_supported == list(SCOPES)`.
  - `test_full_flow_issues_audience_bound_token`:
    - run `/authorize` with PKCE S256 and `resource=https://tutor.example.com/mcp/knowledge`, then the consent GET, then a POST allow with the passcode, then `/token` with the `code_verifier`;
    - the result is a bearer token with `scope == "kb:read"`;
    - `store.verify_access(...)["resource"]` is the knowledge URL.
  - `test_missing_or_foreign_resource_refused`
  - `test_unknown_client_and_bad_redirect_refused`
  - `test_plain_pkce_refused`
  - `test_consent_page_headers_and_lockout`: the three headers; 5 wrong passcodes, then the 6th answers 429.
  - `test_deny_redirects_access_denied`
  - `test_routes_absent_when_not_public`: with `public_mode=False`, `/.well-known/oauth-authorization-server` and `/oauth/consent` answer 404.

- [ ] **Step 2: Run the tests and confirm they fail**

- [ ] **Step 3: Implement.** Render the consent page with `html.escape` on every interpolated value. Don't add a template engine.

- [ ] **Step 4: Run the full backend suite.** Expected: all pass.

- [ ] **Step 5: Commit** with the message `OAuth authorization server: CIMD clients, passcode consent, PKCE S256, resource-bound codes`.

### Task 7: Tokens on `/mcp/*`, scopes per tool, Settings revoke, docs and spec

**Files:**
- Modify:
  - `backend/tutor/mcp/http.py` (`McpGuard`, `mount_mcp`);
  - `backend/tutor/api.py` (the protected-resource metadata routes, plus `GET /api/oauth/grants` and `DELETE /api/oauth/grants/{id}` in a small router in `backend/tutor/oauth/routes.py`);
  - `web/src/Settings.tsx` and `web/src/api.ts` (or a new `oauthApi.ts`);
  - `docs/platform/mcp.md`, `docs/platform/running-locally.md`;
  - the spec: add P1–P7 under "Phase 6 amendments" as "Rulings made in plan 6a".
- Test:
  - `backend/tutor/tests/test_mcp_http.py`: replace `test_public_mode_requires_bearer`;
  - `backend/tutor/tests/test_oauth_mcp.py`;
  - `web/src/Settings.test.tsx`.

**Interfaces:**
- **Consumes:** `store.verify_access`, `scopes.TOOL_SCOPES`, `SERVER_SCOPE`, `resource_url` (Task 5), and the `/token` flow from Task 6 (the tests mint tokens with `store` directly).
- **Produces:**
  - `McpGuard(app, *, public_mode, lockout_key, name: str, verify: Callable[[str], Awaitable[dict | None]] | None, base_url: str | None)`.
  - **Public-mode branch, which replaces the passcode check:**
    1. Verify the Bearer token. If it is missing or unknown, or its `resource` is not `resource_url(base_url, name)`, answer 401.
    2. If the token lacks `SERVER_SCOPE[name]`, answer 403.
    3. For a `POST` whose JSON body has `method == "tools/call"`, read the body (capped at 1 MiB, else 413) and replay it to the inner app. If `TOOL_SCOPES[name][params.name]` is missing (unknown tool) or not among the token's scopes, answer 403.
    - Every 401 and 403 carries `WWW-Authenticate: Bearer error="invalid_token"|"insufficient_scope", scope="<needed>", resource_metadata="{base}/.well-known/oauth-protected-resource/mcp/{name}"`.
    - The loopback Host and Origin checks are unchanged.
  - `GET /.well-known/oauth-protected-resource/mcp/{name}` returns `{"resource": resource_url, "authorization_servers": [base], "scopes_supported": [the scopes this server's tools use], "bearer_methods_supported": ["header"]}`. These routes exist in public mode only.
  - `GET /api/oauth/grants` returns `[{id, client_id, client_name, resource, scopes, created_at, last_used_at}]`.
  - `DELETE /api/oauth/grants/{id}` returns 204, or 404.
  - Both are behind the existing `/api` passcode guard and are 404 when not in public mode.
  - **Settings:** a "Connected MCP clients" section listing the grants (client name, server, scopes, last used) with a Revoke button. When none exist, show "No MCP clients are connected." Hide the section when `GET /api/oauth/grants` answers 404.

- [ ] **Step 1: Write the failing tests**
  - `test_token_audience_is_one_server`: a knowledge token at `/mcp/learner/` answers 401 with `resource_metadata` in `WWW-Authenticate`.
  - `test_passcode_bearer_no_longer_works`: `Authorization: Bearer <passcode>` answers 401.
  - `test_read_scope_cannot_call_write_tool`:
    - a `learner:read` token can `initialize` and `tools/call get_progress`;
    - `tools/call remember` answers 403 with `error="insufficient_scope", scope="learner:write"`;
    - the learner store is unchanged.
  - `test_unknown_tool_is_403`
  - `test_body_over_1mib_is_413`
  - `test_revoked_grant_stops_next_request`: revoke through `DELETE /api/oauth/grants/{id}`; the next MCP request answers 401.
  - `test_protected_resource_metadata`: one test per server.
  - `test_loopback_mode_unchanged`: the existing `test_mcp_rejects_foreign_host_and_origin` still passes, and with `public_mode=False` no token is needed from loopback.
  - **`Settings.test.tsx`:**
    - lists a grant and calls `revokeGrant(id)` when Revoke is clicked (driven through the exported action helper, following the `Exports.test.tsx` pattern);
    - shows the empty text;
    - hides the section on 404.

- [ ] **Step 2: Run the tests and confirm they fail**

- [ ] **Step 3: Implement**
  - In `mount_mcp`, pass `name`, `verify` (a `store.verify_access` wrapper run via `anyio.to_thread`) and `base_url`.
  - **`docs/platform/mcp.md`:** cover public mode with OAuth:
    - how a client connects (the server URL, then the sign-in page asks for the passcode);
    - the scope table;
    - revoking from Settings;
    - that external clients' write calls are limited only by their scopes, because the gateway's `ask` rules apply only to the tutor's own agents;
    - that clients without CIMD support cannot connect.
  - **`running-locally.md`:** add `PUBLIC_BASE_URL`.

- [ ] **Step 4: Run the full backend and web suites, the build and the E2E.**
  - E2E: `cd web && npx playwright test`. Expected: all pass.

- [ ] **Step 5: Commit** with the message `Public-mode MCP takes OAuth tokens: one server per token, scopes per tool, revocable from Settings`.

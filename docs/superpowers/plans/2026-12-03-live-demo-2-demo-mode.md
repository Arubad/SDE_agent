# Live Demo 2: Demo Mode and `./demo` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The owner runs `./demo up` and gets a separate, time- and budget-limited copy of the app, served over
Tailscale Funnel. A visitor signs in to it with a one-time link, and everything is torn down afterwards.

**Architecture:**
- **The app:** gains a third mode, `DEMO_MODE`, next to loopback mode and public mode.
  - A `demo_state` row in the demo database holds the budget, the clock, and hashed ticket and pass values.
  - A visitor-pass middleware guards `/api/*`.
  - A spend gate sits on every model call. It hooks the `llm` trace spans in `backend/core/trace.py`.
  - The OAuth server and `/mcp/*` are not mounted.
- **The demo stack:** a second Compose project, `roadmap-tutor-demo`, with its own volumes and port 8100. It reads
  `backend/.env.demo` and is restored from a seed exported from the owner's Kubernetes roadmap.
- **The host script** (`./demo`): drives Compose and Tailscale, keeps a monthly spend ledger, and talks to the
  Worker over a signed HTTP contract. Plan 3 builds the Worker. With no Worker configured, the script prints the
  link instead.

**Tech Stack:** Python 3.12 (FastAPI, SQLAlchemy, Alembic, httpx), Docker Compose v5, Tailscale CLI, React +
TypeScript.

**Spec:** `docs/superpowers/specs/2026-12-03-live-demo-on-request-design.md`, parts 4, 4a, 5 and 5a. Plan 2 of 3.
Plan 1 (the ingestion feed) is independent. Plan 3 (Worker, Telegram, portfolio) builds against the **Worker
contract** fixed in Task 6 below.

## Global Constraints

- **Frozen HF Space files:** `app.py`, `requirements.txt`, `backend/server.py`, `backend/mcp_server.py` and
  `backend/agent/*` are not modified. In particular, the passcode check `backend/agent/access.py` stays as it is,
  and demo sign-in is new code in `backend/tutor`.
- **`deploy_to_hf.py`:** gets exactly one added line, `"demo",` in `IGNORE_PATTERNS`, so the root `./demo` wrapper
  never reaches the Space. Its test is in `backend/tests/test_deploy_isolation.py`. *This edits a file the owner
  listed as frozen, the same kind of one-line change the owner approved on 2026-12-03 for `evals/**`. Flag it in
  the handoff.*
- **Pins:** keep `fastmcp>=3.4,<4` and `mcp<2`.
- **The owner's data:** `backend/.env` is never read, printed or copied by the demo. The owner's `postgres` and
  `tutor` databases are only read: `export-seed` reads, nothing writes.
- **Limits:** $1.00 per demo, $10.00 per calendar month (local time). 45 minutes from sign-in. A 10-minute sign-in
  window after going live. One new roadmap per demo, however it is created.
- **Lifetimes:** a ticket is valid until the sign-in window closes, for one use. The pass is valid until the demo
  ends.
- **Visitor messages:** the visitor sees these exact texts:
  - `This demo's budget is used up.` when the budget is gone;
  - `This demo has ended.` after the end;
  - `A demo can add one new roadmap.` on a second roadmap.
- **Keys in the demo** (`backend/.env.demo`):
  - in: Anthropic, `YOUTUBE_API_KEY`, `CONTEXT7_API_KEY`, and a new public-repo read-only `GITHUB_TOKEN`;
  - `YTDLP_COOKIES_BROWSER` is allowed;
  - `GEMINI_API_KEY` is absent, and `TRANSCRIPT_ROUTES` must not contain `gemini`.
- **Notes export:** `NOTES_EXPORT=false` in the demo, and no host notes folder is mounted.
- **Compose:** never run `docker compose config` without `-q`. Compose commands need `SEARXNG_SECRET` set.
- **Tests:** Python tests run with `DATABASE_URL=postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor
  REQUIRE_DB=1`; web tests with `cd web && npm test`.
- **Migrations:** the next one is `0016` if plan 1 has landed (it adds `0015`), else `0015`. Set `down_revision` to
  whatever the head is when you start.

## Review Focus

1. **A forwarded or reused link:** a second redemption of a ticket, or one after the sign-in window, is refused with
   401, and that IP's lockout counter goes up (Task 2, `test_ticket_is_single_use_and_expires`; Task 3,
   `test_redeem_refusals_count_toward_lockout`).
2. **A visitor spoofing `X-Forwarded-For` to dodge the lockout:** only the last entry, the one Tailscale appends, is
   used (Task 3, `test_lockout_key_uses_last_forwarded_entry`).
3. **The script killed mid-demo** (Ctrl+C, a closed terminal sending SIGHUP, an exception): teardown still runs,
   and `./demo down` run twice is harmless (Task 6, `test_teardown_runs_on_signal_and_error`,
   `test_down_is_idempotent`).
4. **Spend while calls run concurrently:** cost is recorded even when a call raises after usage arrives. The gate
   lets at most the calls already in flight finish past the budget, with no new call starting (Task 1,
   `test_listener_gets_cost_of_failed_call`; Task 2, `test_gate_refuses_after_budget`).
5. **The owner's stack running at the same time:** the demo project publishes no port other than
   `127.0.0.1:8100` and mounts no host notes folder (Task 5, `test_demo_compose_overrides`, which parses the YAML
   and runs no Compose).

---

### Task 1: Cost listeners on LLM spans

**Files:**
- Modify: `backend/core/trace.py`
- Test: `backend/tests/test_trace_listeners.py`

**Interfaces:**
- Produces:
  - `trace.add_llm_listener(*, before: Callable[[], None] | None = None, after: Callable[[float], None] | None =
    None) -> Callable[[], None]` returns a function that removes the listener.
  - `before()` runs when a span of `kind="llm"` opens. Anything it raises propagates, which stops the model call.
  - `after(cost_usd)` runs when that span closes, normally or by exception, with `span_cost(span.attrs)`. Anything
    it raises is logged and swallowed.
  - With no listeners, behaviour is unchanged, so the HF Space is unaffected.

- [ ] **Step 1: Write the failing tests.**
  - `test_before_can_stop_an_llm_span`: a `before` that raises `RuntimeError` makes
    `with trace.span("x", kind="llm")` raise it before the body runs.
  - `test_after_gets_span_cost`: set `model=config.HAIKU_MODEL`, `input_tokens=1000` and `output_tokens=100` in the
    span. `after` receives `span_cost` of those attributes, which is greater than 0.
  - `test_listener_gets_cost_of_failed_call`: set tokens, then raise inside the span. `after` still gets the cost,
    and the exception propagates.
  - `test_step_spans_do_not_notify`.
  - `test_remove_listener`.

- [ ] **Step 2: Run them.** Run `backend/venv/bin/python -m pytest backend/tests/test_trace_listeners.py -q`.
  Expected: FAIL.

- [ ] **Step 3: Implement** a module-level list of listeners, guarded by a lock. Call them from `Trace.span` for
  `kind == "llm"` only.

- [ ] **Step 4: Run them.** Run `backend/venv/bin/python -m pytest backend/tests -q`. Expected: PASS. This is the
  HF Space's suite, so nothing else may change.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/core/trace.py backend/tests/test_trace_listeners.py
  git commit -m "Trace: optional before/after listeners on LLM spans"
  ```

### Task 2: The demo state (clock, ticket, pass, spend, roadmap limit)

**Files:**
- Create: `backend/tutor/migrations/versions/00NN_demo_state.py`, numbered as in Global Constraints
- Modify: `backend/tutor/models.py` (`DemoState`)
- Create: `backend/tutor/demo/__init__.py`, `backend/tutor/demo/state.py`
- Modify: `backend/tutor/repo.py` `create_roadmap` (the one-roadmap rule)
- Test: `backend/tutor/tests/test_demo_state.py`

**Interfaces:**
- Consumes: `trace.add_llm_listener` (Task 1).
- Produces:
  - `DemoState`, a table holding at most one row, with these columns:
    - `id int PK` (CHECK `id = 1`);
    - `budget_usd numeric(8,4)`, `spent_usd numeric(10,6)` default 0, `minutes int`;
    - `signin_deadline timestamptz`, `redeemed_at timestamptz NULL`, `ends_at timestamptz NULL`;
    - `ticket_sha256 text`, `pass_sha256 text NULL`;
    - `seed_slug text`.
  - `state.start(session, *, budget_usd: float, minutes: int = 45, signin_minutes: int = 10, seed_slug: str, now:
    datetime) -> str` returns the raw ticket (32 random bytes, urlsafe base64). It replaces any earlier row.
  - `state.redeem(session, ticket: str, now: datetime) -> tuple[str, datetime]` returns `(raw_pass, ends_at)`.
    It raises `state.Refused("invalid")` when the hash is wrong or already redeemed, and `Refused("expired")` after
    the sign-in deadline. It sets `redeemed_at`, `ends_at = now + minutes` and `pass_sha256`.
  - `state.check_pass(session, raw: str | None, now) -> Literal["ok", "invalid", "ended"]` compares hashes in
    constant time.
  - `state.status(session, now) -> dict` returns `{"active", "redeemed_at", "ends_at", "signin_deadline",
    "budget_usd", "spent_usd", "ended": bool, "budget_left_usd"}`, with times in ISO format. `ended` means
    `now >= ends_at`, or the sign-in deadline passed with no redemption.
  - `state.record_spend(engine, usd: float) -> None` runs `UPDATE … SET spent_usd = spent_usd + :usd` in its own
    transaction, never raises, and does nothing when there is no row.
  - `state.gate(engine) -> None` raises `state.BudgetUsedUp` when `spent_usd >= budget_usd`. `BudgetUsedUp`
    subclasses `backend.core.llm.LLMUnavailable`, with the message `This demo's budget is used up.`
  - `state.install(engine) -> Callable[[], None]` registers `gate` and `record_spend` as LLM listeners.
  - `state.DemoLimit(ValueError)`, with the message `A demo can add one new roadmap.` It is raised by
    `repo.create_roadmap` when a `demo_state` row exists and a roadmap other than `seed_slug` already exists. The
    REST route already maps `ValueError` to 422. The ingest MCP tool surfaces the message as its error.

- [ ] **Step 1: Write the failing tests**, with a fixed `now`.
  - `test_ticket_is_single_use_and_expires`: `start` then `redeem` works once. A second redeem raises
    `Refused("invalid")`. A fresh `start` redeemed at `signin_deadline + 1s` raises `Refused("expired")`.
  - `test_redeem_sets_45_minute_end`: `ends_at == now + 45 min`.
  - `test_check_pass_states`: `ok` with the pass, `invalid` with a wrong one or `None`, `ended` after `ends_at`.
  - `test_status_ended_when_nobody_signs_in`: past the deadline with no redemption, `ended` is True.
  - `test_record_spend_accumulates`: three records of 0.1 give `spent_usd == 0.3` (approximately).
  - `test_gate_refuses_after_budget`: budget 0.10, spend 0.10, and `gate` raises `BudgetUsedUp` with the exact
    message.
  - `test_no_demo_row_means_no_gate_and_no_limit`: in a database with no row, `gate` passes and `create_roadmap`
    works twice.
  - `test_second_roadmap_refused_in_demo`: with the seed roadmap `kubernetes` present, one new roadmap is created
    and the second raises `DemoLimit` with the exact message.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_demo_state.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement** the migration, the model, `state.py` and the `create_roadmap` check. Store only hashes,
  never the raw ticket or pass.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests -q -k "demo_state or roadmap"`. Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/migrations/versions/ backend/tutor/models.py backend/tutor/demo/ backend/tutor/repo.py backend/tutor/tests/test_demo_state.py
  git commit -m "Demo: state row with ticket, pass, clock, spend gate and one-roadmap limit"
  ```

### Task 3: `DEMO_MODE` in the API

**Files:**
- Modify: `backend/tutor/settings.py` (`demo_mode: bool`)
- Modify: `backend/tutor/api.py` (middleware, routes, MCP mounting, `/api/health`)
- Create: `backend/tutor/demo/routes.py`
- Test: `backend/tutor/tests/test_demo_api.py`

**Interfaces:**
- Consumes: `state.*` (Task 2).
- Produces:
  - **Settings validation:**
    - `DEMO_MODE=true` requires `PUBLIC_BASE_URL`;
    - it is refused together with `PUBLIC_MODE=true`;
    - it forces `notes_export=False`;
    - it refuses a `TRANSCRIPT_ROUTES` containing `gemini`.

    Each violation raises a `SettingsError` with a message naming the variable.
  - **Startup:** in demo mode, the lifespan calls `state.install(engine)` and skips `mount_mcp`, which means no
    `/mcp/*` and no OAuth routes.
  - **The demo middleware** applies to `/api/*`, except `/api/health` and `POST /api/demo/redeem`:
    - The `Host` must be `PUBLIC_BASE_URL`'s host, else 403.
    - A present `Origin` must equal `PUBLIC_BASE_URL`, else 403.
    - Then `state.check_pass(X-Access-Code)` decides: `invalid` gives 401 `Passcode required` and counts a lockout
      failure; `ended` gives 410 `This demo has ended.`
  - **The lockout key** in demo mode is the last comma-separated entry of `X-Forwarded-For`, else the TCP peer.
    `CF-Connecting-IP` is not trusted. Use 5 failures per 15 minutes, the same numbers as the existing lockout,
    with a lockout store owned by `backend/tutor` (not `backend/agent/access.py`).
  - **Routes:**
    - `POST /api/demo/redeem {"ticket": str}` answers 200 `{"pass", "ends_at", "budget_usd"}`, or 401
      `{"error": "This link was already used or has expired."}`.
    - `GET /api/demo/status` returns `state.status`.
  - **Health:** `/api/health` gains `"demo_mode": bool`.

- [ ] **Step 1: Write the failing tests** with FastAPI's `TestClient`, `DEMO_MODE=true` and
  `PUBLIC_BASE_URL=https://demo-host.example.ts.net`. Send `Host: demo-host.example.ts.net` unless a test says
  otherwise.
  - `test_demo_settings_validation`: each of the four rules above raises `SettingsError`.
  - `test_redeem_then_api_works`: `state.start` in the database, then redeem. `GET /api/roadmaps` with the pass
    returns 200, and without it 401.
  - `test_wrong_host_or_origin_refused`: 403 for each.
  - `test_redeem_refusals_count_toward_lockout`: 5 bad redeems from `X-Forwarded-For: 1.2.3.4`, and the 6th answers
    429.
  - `test_lockout_key_uses_last_forwarded_entry`: `X-Forwarded-For: 9.9.9.9, 1.2.3.4` counts against `1.2.3.4`.
  - `test_ended_demo_answers_410`: with the clock past `ends_at`, the response is 410 with the exact message.
  - `test_no_mcp_or_oauth_routes_in_demo`: `/mcp/knowledge/` and `/.well-known/oauth-authorization-server` answer
    404.
  - `test_budget_message_reaches_the_client`: exhaust the budget, then `POST /api/roadmaps/{slug}/parse` answers
    503 with a body containing `This demo's budget is used up.`
  - `test_loopback_and_public_modes_unchanged`: the existing suites `test_roadmap_api.py` and `test_oauth*.py` pass
    unchanged. This is a run step, not a new test.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_demo_api.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** Put the demo middleware next to the two existing ones, as a third branch on the mode.
  Keep the routes in `demo/routes.py` and include them only in demo mode.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests -q`. Expected: PASS, all of it.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/settings.py backend/tutor/api.py backend/tutor/demo/routes.py backend/tutor/tests/test_demo_api.py
  git commit -m "Demo mode: visitor-pass guard, redeem and status routes, no MCP/OAuth, Funnel lockout key"
  ```

### Task 4: CLI commands for the seed and the demo state

**Files:**
- Modify: `backend/tutor/__main__.py` (a `demo` subcommand group)
- Create: `backend/tutor/demo/seed.py`
- Test: `backend/tutor/tests/test_demo_seed.py`

**Interfaces:**
- Produces, as `python -m backend.tutor demo <cmd>`:
  - **`export-seed --slug kubernetes [--exclude-url PREFIX ...]`** writes gzip JSON lines to stdout. Each line is
    `{"table": ..., "row": {...}}`, for the roadmap, its resources, documents and sections, then one
    `{"table": "qdrant", "point": {"id", "vector", "payload"}}` per point of that roadmap in `roadmap_chunks`,
    filtered by the roadmap's id in the payload, plus a first line `{"meta": {"embedder": <settings embedder
    name>, "exported_at"}}`.
    - `--exclude-url` drops documents, and their sections and points, whose URL starts with the prefix.
    - Read-only on the source.
    - It never includes `tutor_sessions`, `learner_facts`, `skill_progress`, `approvals`, `study_*`,
      `answer_cache`, `llm_memo`, `oauth_*`, `http_cache`, `agent_actions`, `jobs` or `ingest_events`.
  - **`import-seed`** reads that stream on stdin into an empty demo database and Qdrant. It refuses (exit 2) if any
    roadmap already exists or the embedder name differs from the meta line.
  - **`start --budget USD [--minutes 45] [--signin-minutes 10] --seed-slug kubernetes`** prints
    `{"ticket", "signin_deadline"}` as JSON and refuses (exit 2) unless the settings have `demo_mode`.
  - **`status`** prints `state.status` plus `"roadmaps": [{"slug", "title", "status", "resources", "chunks"}]`
    for the roadmaps other than the seed.

- [ ] **Step 1: Write the failing tests.**
  - `test_export_import_round_trip`: seed a roadmap with 2 resources, 2 documents, 3 sections and their points in
    an in-memory Qdrant, as `eval/tutor_stack.py` builds one. Also add a `tutor_sessions` row and a
    `learner_facts` row. Export, then import into a fresh database and index. The roadmap, resources, documents,
    sections and points are equal, and there are no session or fact rows.
  - `test_export_excludes_url_prefix`: `--exclude-url https://github.com/off-topic/` drops that document, its
    sections and its points.
  - `test_import_refuses_non_empty_db_and_wrong_embedder`.
  - `test_start_requires_demo_mode`.
  - `test_status_lists_visitor_roadmaps`.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_demo_seed.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement** `seed.py` and the CLI wiring. Copy rows with their original ids so foreign keys hold.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests/test_demo_seed.py -q`. Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/__main__.py backend/tutor/demo/seed.py backend/tutor/tests/test_demo_seed.py
  git commit -m "Demo: export/import the Kubernetes seed; start and status commands"
  ```

### Task 5: The demo Compose project and settings file

**Files:**
- Create: `compose.demo.yaml`, `backend/.env.demo.example`
- Modify: `.gitignore` (add `backend/.env.demo`)
- Test: `backend/tutor/tests/test_demo_compose.py`

**Interfaces:**
- Produces:
  - **Project and commands:** the stack runs as project `roadmap-tutor-demo` with
    `docker compose -f compose.yaml -f compose.demo.yaml -p roadmap-tutor-demo …`.
  - **The `api` service:**
    - `env_file: !override` points at `backend/.env.demo` (required);
    - `ports: !override ["127.0.0.1:8100:8000"]`;
    - `volumes: !override [whisper_models:/home/tutor/.cache/huggingface]`;
    - `environment` adds `DEMO_MODE: "true"` and `NOTES_EXPORT: "false"`.
  - **The other services:** `qdrant`, `searxng`, `playwright-mcp` and `phoenix` get `ports: !reset []`.
  - **`.env.demo.example`:**
    - lists the allowed keys with empty values;
    - sets `TRANSCRIPT_ROUTES=captions,ytdlp_cookies,whisper`, with a comment that `ytdlp_cookies` needs
      `YTDLP_COOKIES_BROWSER`;
    - includes a commented `PUBLIC_BASE_URL=https://<machine>.<tailnet>.ts.net`;
    - includes `DEMO_WORKER_URL=` and `DEMO_SHARED_SECRET=`;
    - has a header comment: "never copy backend/.env here".

- [ ] **Step 1: Write the failing test.** `test_demo_compose_overrides` parses `compose.demo.yaml` with PyYAML,
  using a loader that accepts the `!override` and `!reset` tags, and runs no Compose. It asserts:
  - the api `ports` are exactly `["127.0.0.1:8100:8000"]`;
  - the api volumes don't mention `RoadmapTutor/notes`;
  - the env file is `backend/.env.demo`;
  - `DEMO_MODE` is `"true"` and `NOTES_EXPORT` is `"false"`;
  - every other service in `compose.yaml` that has `ports` gets `!reset []` here.

  `test_env_demo_example_has_no_gemini` asserts that `GEMINI_API_KEY` is not in the example and that its
  `TRANSCRIPT_ROUTES` line has no `gemini`.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_demo_compose.py -q`. Expected: FAIL.

- [ ] **Step 3: Write** the two files and the `.gitignore` line.

- [ ] **Step 4: Run them**, and validate the merged file with
  `SEARXNG_SECRET=x docker compose -f compose.yaml -f compose.demo.yaml -p roadmap-tutor-demo config -q`. Use `-q`
  only, and only after copying `.env.demo.example` to a temporary `backend/.env.demo` if none exists; delete the
  temporary copy afterwards. Expected: the tests PASS, and `config -q` exits 0.

- [ ] **Step 5: Commit**
  ```bash
  git add compose.demo.yaml backend/.env.demo.example .gitignore backend/tutor/tests/test_demo_compose.py
  git commit -m "Demo: separate Compose project on port 8100 with its own settings file"
  ```

### Task 6: The host script `./demo` and the Worker contract

**Files:**
- Create: `demo` (an executable wrapper: `exec backend/venv/bin/python -m backend.tutor.demo.host "$@"`)
- Create: `backend/tutor/demo/host.py`, `backend/tutor/demo/worker_client.py`, `backend/tutor/demo/ledger.py`
- Modify: `deploy_to_hf.py` (add `"demo",` to `IGNORE_PATTERNS`), `backend/tests/test_deploy_isolation.py` (add
  `"demo"` to `IGNORED`)
- Test: `backend/tutor/tests/test_demo_host.py`

**Interfaces. The Worker contract, which plan 3 implements exactly:**
- **Base URL and secret:** `DEMO_WORKER_URL` and `DEMO_SHARED_SECRET` come from `backend/.env.demo`, which the host
  script reads directly. When either is empty, every Worker call is skipped and the script prints the visitor URL
  instead.
- **Signing:** every call is a `POST` with a JSON body and these headers:
  - `X-Demo-Timestamp`: unix seconds;
  - `X-Demo-Signature`: lowercase hex of `HMAC-SHA256(secret, f"{timestamp}\n{method}\n{path}\n{sha256_hex(body_bytes)}")`.

  The Worker rejects a timestamp more than 60 s from its clock (401).
- **`POST /live`:** body `{"url": "https://<host>/#demo=<ticket>", "signin_deadline": iso, "budget_usd": float}`.
- **`POST /progress`:** body `{"line": str}`, at most 200 characters, one milestone. The Worker adds the time.
- **`POST /offline`:** body `{"reason": "time" | "budget" | "owner" | "no_signin" | "error", "spent_usd": float,
  "month_usd": float}`.
- **Responses:** 2xx means accepted. The script retries a failed call 3 times (1 s, 2 s, 4 s), then logs loudly and
  carries on. `/offline` failures make the exit code non-zero.

**Interfaces. Python:**
- `worker_client.sign(secret: str, ts: int, method: str, path: str, body: bytes) -> str`.
- `worker_client.WorkerClient(base_url: str | None, secret: str | None, http: httpx.Client)` with `.live(...)`,
  `.progress(line)` and `.offline(reason, spent_usd, month_usd)`.
- `ledger.Ledger(path: Path)`: `month_total(month: str) -> float`, and `append(spent_usd, reason, ended_at)`, which
  writes one JSON line. The default path is `~/RoadmapTutor/demo/ledger.jsonl`.
- `host.main(argv, *, run=subprocess.run, popen=subprocess.Popen, clock=time.time, sleep=time.sleep, http=None) ->
  int` takes the subcommands below. Everything external is injected, so the tests use fakes.

  **`up`**, in order:
  1. Refuse (exit 2) if `month_total >= 10`; set `budget = min(1.00, 10 - month_total)`.
  2. Read `PUBLIC_BASE_URL` from `backend/.env.demo`. If it is empty, read the host from
     `tailscale status --json` (`Self.DNSName`, trailing dot removed) and print the line to add.
  3. `compose up -d --wait`.
  4. `import-seed < ~/RoadmapTutor/demo/seed.jsonl.gz`. A missing seed means "run `./demo snapshot` first" and exit
     2.
  5. `demo start --budget <budget> --seed-slug kubernetes`.
  6. Start `tailscale funnel 8100` as a foreground child process.
  7. Call `WorkerClient.live`.
  8. Loop every 15 s on `demo status` until the demo ends:
     - post the progress lines: `visitor signed in`; `added roadmap "<title>", ingesting`; `ingestion finished:
       <n> resources, <m> chunks`; `80% of the budget used`; `5 minutes left`;
     - end with `no_signin` when nobody redeemed by the deadline, `time` after `ends_at`, or `budget` when
       `budget_left_usd <= 0`.
  9. Teardown.

  **Teardown** runs on every exit path, from `try/finally` plus SIGINT, SIGTERM and SIGHUP handlers, in this
  order:
  1. `WorkerClient.offline`;
  2. terminate the Funnel child and confirm with `tailscale funnel status` that port 8100 is no longer served;
  3. `compose down -v --remove-orphans` for the demo project;
  4. `ledger.append`.

  Each step is attempted even if an earlier one failed. A failed step is printed in red and makes the exit code 1.

  **`down`** runs the same teardown from any state. It's idempotent: if nothing is running, every step is a no-op
  and the exit code is 0. It reads the spend from `demo status` if the stack is still up, else records 0.

  **`snapshot [--exclude-url PREFIX ...]`** runs `export-seed` in the **owner's** stack, through `docker compose
  exec -T api …` in project `roadmap-tutor`, writing `~/RoadmapTutor/demo/seed.jsonl.gz`.

  **`status`** prints whether the demo project is up, whether the Funnel serves 8100, and the month total.

- [ ] **Step 1: Write the failing tests** with fakes for `run`, `popen`, `clock`, `sleep` and an
  `httpx.MockTransport` Worker.
  - `test_sign_matches_known_vector`: `sign("test-secret", 1700000000, "POST", "/live", b'{"a":1}') ==
    "fb1d9d3fe809cff31559db56348e6b9b9c28e18b88e7fb26753dfc24308d4757"`. Plan 3's Worker tests check the same
    value.
  - `test_up_refuses_when_month_spent`: the ledger totals 10.00 this month, so the exit code is 2 and no Compose
    command runs.
  - `test_budget_is_min_of_1_and_month_left`: with 9.40 already spent, `start --budget 0.6` is called (0.6
    formatted as `0.60`).
  - `test_up_happy_path_order`: the recorded commands come in exactly the order of `up` above, `/live` is posted
    with `#demo=<ticket>` in the URL, and a status where `ended` is true ends with teardown.
  - `test_progress_lines`: a scripted sequence of statuses posts the five milestone lines once each, in order.
  - `test_teardown_runs_on_signal_and_error`: an exception in the loop, and a simulated SIGHUP, both run all 4
    teardown steps.
  - `test_teardown_continues_after_a_failed_step`: `/offline` failing 4 times still runs Funnel stop, Compose down
    and the ledger append, and the exit code is 1.
  - `test_down_is_idempotent`: with nothing running, two calls both exit 0.
  - `test_no_worker_configured_prints_url`: with empty `DEMO_WORKER_URL`, no HTTP call is made and stdout contains
    the visitor URL.
  - `test_deploy_ignores_demo_wrapper`: in `test_deploy_isolation.py`, `"demo"` is in `IGNORED`.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_demo_host.py backend/tests/test_deploy_isolation.py
  -q`. Expected: FAIL.

- [ ] **Step 3: Implement** the files and make `demo` executable (`chmod +x demo`).

- [ ] **Step 4: Run them.** Run the same command. Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add demo backend/tutor/demo/host.py backend/tutor/demo/worker_client.py backend/tutor/demo/ledger.py deploy_to_hf.py backend/tests/test_deploy_isolation.py backend/tutor/tests/test_demo_host.py
  git commit -m "Demo: ./demo up/down/snapshot/status with Funnel, ledger and the signed Worker contract"
  ```

### Task 7: The web app in demo mode

**Files:**
- Modify: `web/src/storage.ts` (`setCode(code, {session: true})` keeps the pass in `sessionStorage`)
- Create: `web/src/demo.ts` (`redeemFromHash(): Promise<DemoInfo | null>`), `web/src/DemoBanner.tsx`
- Modify: `web/src/App.tsx` (redeem on load, then the banner on every page, and the ended screen)
- Modify: `web/src/Settings.tsx` (hide the OAuth "connected apps" section when `/api/health` says `demo_mode`)
- Test: `web/src/demo.test.ts`, `web/src/DemoBanner.test.tsx`

**Interfaces:**
- Consumes: `POST /api/demo/redeem`, `GET /api/demo/status`, and `/api/health.demo_mode` (Task 3).
- Produces:
  - **`redeemFromHash`:**
    - It reads `#demo=<ticket>` and posts it.
    - On 200 it stores the pass with `{session: true}` and removes the hash with `history.replaceState`.
    - On 401 it returns an error the App shows as "This link was already used or has expired."
    - With no hash it returns `null`.
  - **`<DemoBanner status />`:**
    - shows `Live demo · 32:10 left · $0.41 of $1.00 left`;
    - polls `/api/demo/status` every 30 s;
    - turns amber at 5 minutes;
    - shows "This demo has ended." when ended.
  - **Ended state:** any 410 from the API switches the App to a full-page "This demo has ended. Thanks for trying
    it!" screen, with a link back to `https://arubad.github.io`.

- [ ] **Step 1: Write the failing tests.**
  - `demo.test.ts`:
    - `redeems and clears the hash`;
    - `stores the pass in sessionStorage, not localStorage`;
    - `returns null without a hash`;
    - `maps 401 to the used-or-expired message`.
  - `DemoBanner.test.tsx`:
    - `formats time and budget`;
    - `amber under five minutes`;
    - `shows ended`.

- [ ] **Step 2: Run them.** Run `cd web && npx vitest run src/demo.test.ts src/DemoBanner.test.tsx`. Expected: FAIL.

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run them.** Run `cd web && npm test && npm run build`. Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add web/src/storage.ts web/src/demo.ts web/src/DemoBanner.tsx web/src/App.tsx web/src/Settings.tsx web/src/demo.test.ts web/src/DemoBanner.test.tsx
  git commit -m "Web: demo sign-in from the link, countdown banner, ended screen"
  ```

### Task 8: Docs and the first real run (with the owner)

**Files:**
- Create: `docs/platform/demo.md`. It covers:
  - one-time setup: install Tailscale and sign in (the owner does this), enable Funnel, create the public-repo
    GitHub token, fill `~/RoadmapTutor/demo/demo.env` (copied from `docker/demo.env.example`; R-P2-13);
  - `./demo snapshot`, `up`, `down` and `status`;
  - the limits and what a visitor can do;
  - the keys table from spec part 5a.
- Modify: `docs/platform/running-locally.md` (a link to `demo.md`), `README.md` (one line in the platform section)

- [ ] **Step 1: Find the off-topic documents.** List the Kubernetes roadmap's `repo_file` documents and pick the
  off-topic GitHub READMEs the earlier walkthrough found (9 expected). **Show the list to the owner and get a yes**
  before using it as `--exclude-url` prefixes. Nothing is deleted from the owner's database.

- [ ] **Step 2: Owner steps.** These are not automated. The owner installs Tailscale, signs in, runs
  `tailscale funnel` once to approve Funnel for the tailnet, creates the GitHub token, and fills
  `~/RoadmapTutor/demo/demo.env` (from `docker/demo.env.example`; R-P2-13). Never enter the owner's credentials yourself.

- [ ] **Step 3: First real run, with no Worker configured.**
  1. `./demo snapshot --exclude-url …`, then `./demo up`.
  2. Open the printed URL in Brave on another network if possible (a phone on mobile data).
  3. Check: signed in automatically, the banner counts down, Kubernetes tutor turns stream word by word, adding a
     roadmap works and a second is refused with the exact message.
  4. Ctrl+C, then `./demo status` shows nothing running and the URL no longer answers.
  5. Record the spend.

- [ ] **Step 4: Run every suite.** Run the full backend suite with the DB env, then `cd web && npm test`.
  Expected: PASS.

- [ ] **Step 5: Commit the docs**
  ```bash
  git add docs/platform/demo.md docs/platform/running-locally.md README.md
  git commit -m "Docs: running a live demo"
  ```

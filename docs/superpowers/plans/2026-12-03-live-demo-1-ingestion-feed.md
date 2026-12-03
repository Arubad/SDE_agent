# Live Demo 1: Live Ingestion Feed Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The ingestion progress screen shows a live feed, one line per orchestration step (job outcomes, agent tool
calls, stage changes), streamed as it happens and resumable after a reconnect.

**Architecture:** A new append-only `ingest_events` table. Three things write to it:
- the job worker, one line per settled job, worded by the ingest package;
- the ingestion agent's tool-call recorder;
- the settle and finalize steps.

The existing `/api/roadmaps/{slug}/events` SSE stream sends new rows as `step` events, with SSE ids, and accepts
`?after=<id>` to resume. The progress snapshot gains `spent_usd`. `IngestProgress.tsx` renders the feed (mockup "A")
above today's job table, which becomes collapsible.

**Tech Stack:** Python 3.12, SQLAlchemy 2, Alembic, FastAPI SSE, Postgres; React + TypeScript (Vite, Vitest).

**Spec:** `docs/superpowers/specs/2026-12-03-live-demo-on-request-design.md`, part 6 ("The live ingestion feed").
This is plan 1 of 3. Plan 2 (demo mode and `./demo`) and plan 3 (Worker, Telegram, portfolio) do not depend on it.

## Global Constraints

- **Frozen HF Space files:** `app.py`, `deploy_to_hf.py`, `requirements.txt`, `backend/server.py`,
  `backend/mcp_server.py` and `backend/agent/*` are not modified.
- **Pins:** keep `fastmcp>=3.4,<4` and `mcp<2`.
- **Feed privacy:** a feed line shows only what the ingestion report would show: URLs, titles, counts, outcomes and
  reasons. Never page content, transcripts or model prompts.
- **Lifetime:** feed rows are deleted with their roadmap (`ON DELETE CASCADE`).
- **Writing the feed never breaks ingestion:** every feed write catches and logs its own errors, and a job's outcome
  is never changed by one.
- **Wording:** feed lines use plain words, like the mockup: "3,412 words extracted", "split into 6 chapters",
  "paywall → skipped".
- **Tests:** Python tests run against Postgres
  (`DATABASE_URL=postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor REQUIRE_DB=1`, with a
  `pgvector/pgvector:pg16` server on 127.0.0.1:5432). Web tests run with `cd web && npm test`.
- **Migration:** the next migration is `0015`, with `down_revision = "0014"`.

## Review Focus

1. **A reconnect in the middle of an ingestion:** the page resumes after the last line it saw, with no gaps and no
   repeats (Task 4, `test_events_resume_after_id`; Task 5, the `IngestProgress` reconnect test).
2. **A job retried several times:** each failed attempt is one "will retry" warning line, and only the final outcome
   is an error line (Task 2, `test_retry_then_dead_lines`).
3. **The feed write itself failing** (database hiccup, bad payload): the job still completes (Task 1,
   `test_emit_never_raises`; Task 2, `test_job_completes_when_feed_write_fails`).
4. **Long or hostile titles and summaries** (a 5,000-character page title, HTML in an agent summary): lines are
   clipped to 300 characters and rendered as plain text (Task 1, `test_emit_clips_text`; Task 5,
   `renders markup as text`).
5. **A big roadmap with thousands of lines:** the page renders at most the last 500, with a "show N earlier lines"
   control, and stays responsive (Task 5, `caps rendered lines at 500`).

---

### Task 1: The `ingest_events` table and the feed module

**Files:**
- Create: `backend/tutor/migrations/versions/0015_ingest_events.py`
- Modify: `backend/tutor/models.py` (add `IngestEvent` after `AgentAction`)
- Create: `backend/tutor/ingest/feed.py`
- Test: `backend/tutor/tests/test_ingest_feed.py`

**Interfaces:**
- Produces:
  - `IngestEvent`, with columns `id BIGINT identity PK`, `roadmap_id UUID FK roadmaps ON DELETE CASCADE` (indexed
    with `id`), `at timestamptz default now()`, `actor text`, `text text`, `level text` (`info|ok|warn|error`).
  - `feed.ACTORS = ("agent", "page", "playlist", "video", "pdf", "repo", "index", "resource", "stage")`.
  - `feed.emit(engine: Engine, roadmap_id: uuid.UUID, actor: str, text: str, level: str = "info") -> None`. It runs
    in its own transaction, never raises, and clips `text` to 300 characters, adding `…` when it cuts.
  - `feed.events_after(session: Session, roadmap_id: uuid.UUID, after_id: int = 0, limit: int = 500) -> list[dict]`
    returns `{"id": int, "at": iso8601 str, "actor": str, "text": str, "level": str}`, ascending by id.

- [ ] **Step 1: Write the failing tests** in `test_ingest_feed.py`, using the `engine` fixture and a roadmap row
  made the way `test_ingestion_flow.py` makes one.
  - `test_emit_then_read_in_order`: emit 3 lines, then `events_after(s, rid)` returns them in emit order with
    ascending ids.
  - `test_events_after_filters_and_limits`: emit 5, then `events_after(s, rid, after_id=ids[1])` returns the last 3,
    and `limit=2` returns 2.
  - `test_emit_clips_text`: a 5,000-character text is stored as 300 characters, ending in `…`.
  - `test_emit_never_raises`: emit for a roadmap id that does not exist (an FK violation) returns `None` and logs
    at ERROR (`caplog`).
  - `test_events_go_with_their_roadmap`: delete the roadmap, and its events are gone.
  - `test_unknown_level_or_actor_is_rejected_before_writing`: `emit(..., level="loud")` writes nothing and logs.
    Use `assert not events_after(...)`.

- [ ] **Step 2: Run them.** Run
  `pytest backend/tutor/tests/test_ingest_feed.py -q`. Expected: FAIL (`ModuleNotFoundError: backend.tutor.ingest.feed`).

- [ ] **Step 3: Implement** the migration, the model and `feed.emit` / `feed.events_after`. Follow the style of
  `0014_answer_cache.py`. Add one index on `(roadmap_id, id)`.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests/test_ingest_feed.py -q`. Expected: PASS.
  Also run `pytest backend/tutor/tests/test_migrations*.py -q` if that file exists. Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/migrations/versions/0015_ingest_events.py backend/tutor/models.py backend/tutor/ingest/feed.py backend/tutor/tests/test_ingest_feed.py
  git commit -m "Ingestion feed: an append-only ingest_events table and emit/read helpers"
  ```

### Task 2: One feed line per settled job

**Files:**
- Modify: `backend/tutor/jobs/worker.py` (`run_one`, `run_until_idle`, `WorkerPool`)
- Modify: `backend/tutor/ingest/feed.py` (add `describe` and `job_hook`)
- Modify: the three places that start a pool or run jobs, so they pass `on_job=feed.job_hook`:
  `backend/tutor/ingest/handlers.py` (about lines 682 and 689), `backend/tutor/__main__.py` (about line 138), and
  wherever `create_app` starts its `WorkerPool`.
- Test: `backend/tutor/tests/test_ingest_feed.py`, `backend/tutor/tests/test_queue.py`

**Interfaces:**
- Consumes: `feed.emit` (Task 1).
- Produces:
  - `worker.JobHook = Callable[[Engine, Job, str, dict | None, str | None], None]`, called as
    `(engine, job, status, result, error)`. `status` is `done`, `retry` or `dead`. A job whose lease was lost gets no
    call.
  - `run_one(..., on_job: JobHook | None = None)`, `run_until_idle(..., on_job=None)` and
    `WorkerPool(..., on_job=None)` pass the hook through. The worker calls it inside `try/except` with a log.
  - `feed.describe(session: Session, job: Job, status: str, result: dict | None, error: str | None) ->
    tuple[str, str, str] | None` returns `(actor, text, level)`, or `None` for jobs that make no line.
  - `feed.job_hook(engine, job, status, result, error) -> None` calls `describe` and then `emit`.

- [ ] **Step 1: Write the failing tests.**
  - In `test_queue.py`, `test_on_job_hook_gets_each_settled_status`: register a handler that raises
    `RetryableError` once and then returns `{"x": 1}`, and run `run_until_idle(..., on_job=spy)` with `spy`
    recording the call arguments. The recorded statuses are `["retry", "done"]`, with result `{"x": 1}` on the last.
  - In `test_ingest_feed.py`, table-driven `test_describe_lines`. For each case, assert `describe` returns the
    expected `(actor, text-substring, level)`.

    | job type | status / result or error | actor | text contains | level |
    |---|---|---|---|---|
    | `fetch_page` | done, `{"words": 3412}` | `page` | `3,412 words extracted` | `ok` |
    | `fetch_page` | done, `{"duplicate": True}` | `page` | `already fetched` | `info` |
    | `fetch_page` | done, `{"outcome": "paywall"}` | `page` | `paywall → skipped` | `warn` |
    | `expand_playlist` | done, `{"videos": 12}` | `playlist` | `12 videos found` | `ok` |
    | `video` | done, `{"transcript_route": "captions", "segment_route": "chapters"}` | `video` | `transcript via captions` | `ok` |
    | `video` | done, `{"outcome": "video_unavailable"}` | `video` | `unavailable → skipped` | `warn` |
    | `pdf` | done, `{"pages": 9}` | `pdf` | `9 pages` | `ok` |
    | `github_repo` | done, `{"files": 5}` | `repo` | `5 files` | `ok` |
    | `chunk_embed` | done, `{"chunks": 18}` | `index` | `18 chunks embedded` | `ok` |
    | any type | `retry`, error `"RetryableError: timeout"` | per type | `will retry` | `warn` |
    | any type | `dead`, error `"PermanentError: 404"` | per type | `failed: PermanentError: 404` | `error` |
    | `agent_plan`, `agent_recover`, `summarize_document`, `recheck` | done | — | `describe` returns `None` | — |

    The agent writes its own lines (Task 3). Summaries are not orchestration the visitor needs, and there are one
    per document.
  - Each line's subject comes first. It is the resource's URL, else its title, when the payload has a
    `resource_id` or `document_id` that resolves; else the payload's `url`; else the job type's label. Test this
    with `test_describe_names_the_resource`: a `fetch_page` job whose payload resource has url
    `https://kubernetes.io/docs/concepts/workloads/pods/` gives a text starting with that URL.
  - `test_retry_then_dead_lines`: a job that fails retryably twice and is then dead-lettered writes exactly 2 `warn`
    lines and 1 `error` line.
  - `test_job_completes_when_feed_write_fails`: monkeypatch `feed.emit` to raise. The job still ends `done`.

- [ ] **Step 2: Run them.** Run
  `pytest backend/tutor/tests/test_queue.py backend/tutor/tests/test_ingest_feed.py -q`. Expected: the new tests
  FAIL.

- [ ] **Step 3: Implement** the hook parameter in `worker.py`, then `describe` and `job_hook` in `feed.py`, and wire
  `on_job=feed.job_hook` at every pool and run call site.
  - Find the call sites with `grep -rn "WorkerPool(\|run_until_idle(" backend/tutor --include=*.py | grep -v tests`.
  - In `run_one`, `queue.fail` returns `"dead"` or something else; treat anything that isn't `"dead"` as `"retry"`.
  - Unknown result keys fall back to `"{subject}: done"`. The other `outcome` reasons use the wording in
    `web/src/format.ts` `reasonText`; mirror that table in Python. Don't call the web code.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests -q -k "feed or queue or ingestion_flow"`. Expected:
  PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/jobs/worker.py backend/tutor/ingest/feed.py backend/tutor/ingest/handlers.py backend/tutor/__main__.py backend/tutor/api.py backend/tutor/tests/test_queue.py backend/tutor/tests/test_ingest_feed.py
  git commit -m "Ingestion feed: one line per settled job"
  ```

### Task 3: Agent tool calls and stage lines

**Files:**
- Modify: `backend/tutor/ingest/agent_tools.py` (where `AgentAction(...)` is added, about line 212)
- Modify: `backend/tutor/ingest/agent.py` (the `tool="run"` row, about line 93)
- Modify: `backend/tutor/jobs/worker.py` `_maybe_settle` (after the CAS is won)
- Modify: `backend/tutor/ingest/report.py` `finalize_roadmap` (after a successful `_finalize`, and after the
  `failed` fallback)
- Modify: `backend/tutor/ingest/service.py` (where approval enqueues the first jobs, about line 120)
- Test: `backend/tutor/tests/test_ingest_feed.py`, `backend/tutor/tests/test_ingest_agent.py`

**Interfaces:**
- Consumes: `feed.emit`.
- Produces the stage lines, all with actor `stage`. The web derives its stage chips from the progress snapshot
  (Task 5), not from these lines; they are for reading.
  - On approval: `Plan: N resources queued`.
  - When the CAS is won: `All jobs finished, checking for gaps`.
  - After finalize: `Ready: N resources, M chunks`, or `Ready with gaps: …`, or `Failed: …`. Levels `ok`, `warn`
    and `error`.

- [ ] **Step 1: Write the failing tests.**
  - `test_agent_tool_call_writes_a_line` (in `test_ingest_agent.py`, with the fake LLM provider the file already
    uses): after a plan run that calls `kb_status` and `web_search`, `events_after` has lines with actor `agent`,
    whose texts start `kb_status →` and `web_search →`. Outcomes map to levels: `ok` to `info`, `refused` to `warn`,
    `error` to `error`.
  - `test_agent_run_line_has_cost`: the run line reads like `agent run finished: <stop>, 4 steps, $0.0123`.
  - `test_stage_lines_in_order`: through a full fake ingestion (as `test_ingestion_flow.py` runs one), the `stage`
    lines appear in the order `Plan:`, `All jobs finished`, `Ready`.

- [ ] **Step 2: Run them.** Run
  `pytest backend/tutor/tests/test_ingest_feed.py backend/tutor/tests/test_ingest_agent.py -q`. Expected: the new
  tests FAIL.

- [ ] **Step 3: Implement** a `feed.emit` call at each of the five places. The agent line text is
  `f"{tool} → {summary}"`, from the summary the `AgentAction` row already stores. Don't add any new detail, which
  keeps the privacy rule.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests -q -k "feed or agent or ingestion_flow or report"`.
  Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/ingest/agent_tools.py backend/tutor/ingest/agent.py backend/tutor/jobs/worker.py backend/tutor/ingest/report.py backend/tutor/ingest/service.py backend/tutor/tests/test_ingest_feed.py backend/tutor/tests/test_ingest_agent.py
  git commit -m "Ingestion feed: agent tool calls and stage lines"
  ```

### Task 4: Stream the feed, resumable, and report spend

**Files:**
- Modify: `backend/tutor/api.py` (the `/api/roadmaps/{slug}/events` route, about lines 390–413)
- Modify: `backend/tutor/ingest/service.py` `progress()` (add `spent_usd`)
- Test: `backend/tutor/tests/test_roadmap_api.py`

**Interfaces:**
- Consumes: `feed.events_after` (Task 1), `agent_tools.spent_usd(session, roadmap_id)`,
  `summaries.summary_spend(engine, roadmap_id)`.
- Produces:
  - `GET /api/roadmaps/{slug}/events?after=<int>`. An `after` that is missing, negative or not an integer means 0;
    there is no 400.
  - On each tick it sends, in order: every new feed row as `id: <row id>\nevent: step\ndata: <json row>\n\n`, then
    the existing `progress` frame.
  - It sends at most 500 steps per tick. The rest follow on the next tick, so a big backlog streams quickly without
    one huge frame.
  - The `done` frame comes only after the final steps have been sent.
  - The `progress` JSON gains `"spent_usd": float`, the agent spend plus the summary spend, rounded to 4 places.

- [ ] **Step 1: Write the failing tests** in `test_roadmap_api.py`, with the existing `_events` helper extended to
  return SSE ids.
  - `test_events_stream_steps_before_progress`: seed 3 feed rows, then open the stream. The first 3 events are
    `step`, with ascending ids, before the first `progress`.
  - `test_events_resume_after_id`: seed 5, then open `?after=<id of row 2>`. Exactly rows 3–5 arrive as steps.
  - `test_events_bad_after_is_zero`: `?after=abc` streams all rows.
  - `test_events_done_after_last_steps`: on a terminal roadmap with rows, every step arrives before `done`.
  - `test_progress_has_spent_usd`: an `agent_actions` row costing `0.0123` plus a done `summarize_document` job with
    `result.cost_usd = 0.002` gives `spent_usd == 0.0143`.

- [ ] **Step 2: Run them.** Run `pytest backend/tutor/tests/test_roadmap_api.py -q`. Expected: the new tests FAIL.

- [ ] **Step 3: Implement** the route and the `progress()` change. Read the steps and the snapshot in the same
  `run_in_threadpool` call, so a step is never sent after a `done` it belongs before.

- [ ] **Step 4: Run them.** Run `pytest backend/tutor/tests/test_roadmap_api.py -q`. Expected: PASS, including the
  existing `test_events_*` tests.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/tutor/api.py backend/tutor/ingest/service.py backend/tutor/tests/test_roadmap_api.py
  git commit -m "Ingestion feed: stream steps with SSE ids, resume with ?after, report spend"
  ```

### Task 5: The feed in the web app

**Files:**
- Modify: `web/src/stream.ts` (`followEvents` accepts `path: string | (() => string)`, read again on each
  reconnect)
- Modify: `web/src/api.ts` (the `Progress` type gains `spent_usd?: number`; new `FeedLine` type)
- Create: `web/src/IngestFeed.tsx`, `web/src/ingestStage.ts`
- Modify: `web/src/IngestProgress.tsx` (keep the lines, track the last id, render `IngestFeed` above a collapsible
  `<details>` holding today's job table and resource list)
- Modify: `web/src/styles.css`
- Test: `web/src/IngestFeed.test.tsx`, `web/src/ingestStage.test.ts`, `web/src/stream.test.ts`

**Interfaces:**
- Consumes: the `step` and `progress` events (Task 4).
- Produces:
  - `type FeedLine = { id: number; at: string; actor: string; text: string; level: "info" | "ok" | "warn" | "error" }`.
  - `stageOf(p: Progress): "plan" | "fetch" | "embed" | "gaps" | "ready"`:
    - `ready` when the status is terminal;
    - `gaps` when the status is `finalizing`, or an `agent_recover` job is queued or running;
    - `embed` when no fetch-type job is queued or running but `chunk_embed` is;
    - `fetch` when any of `ingest_resource`, `fetch_page`, `expand_playlist`, `video`, `pdf` or `github_repo` is
      queued or running;
    - otherwise `plan`.
  - `<IngestFeed lines: FeedLine[]; stage: Stage; elapsedS: number; spentUsd: number | undefined />`.
    - **Chips:** labelled `Plan`, `Fetch & transcribe`, `Chunk & embed`, `Check gaps`, `Ready`. Finished chips
      show `✓`; the current one is highlighted.
    - **Header:** reads `MM:SS elapsed · $0.031 spent` (3 decimals), and omits the spend when it is undefined.
    - **Lines:** each shows `HH:MM:SS`, the actor and the text, coloured by level, as plain text with no
      `dangerouslySetInnerHTML`.
    - **Cap:** at most the last 500 lines render, behind a "show N earlier lines" button.
    - **Scrolling:** the view auto-scrolls to new lines unless the user has scrolled up.

- [ ] **Step 1: Write the failing tests.**
  - `ingestStage.test.ts`: one case per stage rule above, plus "terminal wins over queued jobs".
  - `IngestFeed.test.tsx`:
    - `renders lines with actor and level class`;
    - `renders markup as text`: a line text `<b>x</b>` shows literally;
    - `caps rendered lines at 500`: with 650 lines, 500 render, and the button reads "Show 150 earlier lines";
    - `marks finished stages`: at stage `embed`, Plan and Fetch show `✓`;
    - `omits spend when unknown`.
  - `stream.test.ts`, `followEvents re-reads a path function on reconnect`: after the first stream ends early, the
    second fetch uses the path the function returns then.
  - An `IngestProgress` reconnect test, in the existing `IngestProgress` test file if there is one, else in
    `IngestFeed.test.tsx` with a mocked fetch. The first stream sends steps 1–2 and ends; the reconnect URL has
    `?after=2`; the lines shown are exactly 1–3, with no repeats.

- [ ] **Step 2: Run them.** Run `cd web && npx vitest run src/IngestFeed.test.tsx src/ingestStage.test.ts
  src/stream.test.ts`. Expected: FAIL.

- [ ] **Step 3: Implement.**
  - Elapsed time counts from the first line's `at`, ticking each second while not terminal.
  - Keep the lines in component state, deduplicated by `id`.
  - Style it after the mockup: dark monospace lines, with green `ok`, amber `warn`, red `error` and purple
    `agent` actor.

- [ ] **Step 4: Run them.** Run `cd web && npm test && npm run build`. Expected: all tests PASS, and the build
  succeeds.

- [ ] **Step 5: Commit**
  ```bash
  git add web/src/stream.ts web/src/api.ts web/src/IngestFeed.tsx web/src/ingestStage.ts web/src/IngestProgress.tsx web/src/styles.css web/src/IngestFeed.test.tsx web/src/ingestStage.test.ts web/src/stream.test.ts
  git commit -m "Web: live ingestion feed with stage chips, resumable stream"
  ```

### Task 6: Docs and a live check

**Files:**
- Modify: `docs/platform/ingestion.md` if it exists (else the ingestion section of `README.md`'s Roadmap Tutor
  platform part), with one short subsection, "Live feed": what writes lines, the privacy rule, and resume with
  `?after`.

- [ ] **Step 1: Run the whole backend suite.** Run
  `DATABASE_URL=postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor REQUIRE_DB=1 backend/venv/bin/python -m
  pytest backend -q`. Expected: no failures.

- [ ] **Step 2: Live check.** Rebuild the local stack (`docker compose up -d --build --wait`, with `SEARXNG_SECRET`
  exported). Then:
  - add a small roadmap with 2 pages and 1 video in the web app;
  - watch the feed fill;
  - reload the page mid-ingestion and confirm the lines continue without repeats;
  - take a screenshot of the finished feed.

  Don't do this on the owner's Kubernetes roadmap. Delete the test roadmap afterwards.

- [ ] **Step 3: Commit the docs**
  ```bash
  git add docs/platform/ingestion.md
  git commit -m "Docs: the live ingestion feed"
  ```

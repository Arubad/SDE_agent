# Live Demo 3: Cloudflare Worker, Telegram and Portfolio Waiting Page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A visitor clicks **Try the live demo** on arubad.github.io. They wait on a page that offers the
walkthrough video while the owner's phone gets a Telegram message, and they are let into the demo the moment
`./demo up` reports it live. The owner's Telegram chat keeps one summary per visitor.

**Architecture:** A Cloudflare Worker in this repo under `demo-worker/`.
- **State:** one Durable Object (SQLite-backed, free plan) holds the coordinator state, so reads are consistent and
  only one visitor holds the demo.
- **Logic:** a pure state machine in `src/machine.ts`, tested without Cloudflare. The Durable Object and the HTTP
  layer are thin wrappers, and Telegram is reached by `fetch`.
- **The waiting page:** a self-contained static page in the portfolio repo (`demo/roadmap-tutor/index.html`) that
  polls the Worker. A new project card links to it.

**Tech Stack:** TypeScript, Cloudflare Workers + Durable Objects (Wrangler), Vitest, Telegram Bot API; plain HTML,
CSS and JS for the portfolio (no build step).

**Spec:** `docs/superpowers/specs/2026-12-03-live-demo-on-request-design.md`, parts 1, 2, 3 and 4a. Plan 3 of 3. It
implements the **Worker contract** fixed in plan 2, Task 6: endpoints, bodies, signing and the test vector.

## Global Constraints

- **Signing (from plan 2):** signed endpoints `POST /live`, `/progress` and `/offline` carry `X-Demo-Timestamp`
  (unix s) and `X-Demo-Signature` = lowercase hex `HMAC-SHA256(secret, `${ts}\n${method}\n${path}\n${sha256hex(body)}`)`.
  The Worker rejects a timestamp more than 60 s off with 401. Test vector:
  `sign("test-secret", 1700000000, "POST", "/live", '{"a":1}') = fb1d9d3fe809cff31559db56348e6b9b9c28e18b88e7fb26753dfc24308d4757`.
- **Bodies (from plan 2):**
  - `/live {url, signin_deadline, budget_usd}`;
  - `/progress {line}`, at most 200 characters;
  - `/offline {reason: time|budget|owner|no_signin|error, spent_usd, month_usd}`.
- **Timers (spec 4a):**
  - a request lives 30 min from `/request`, and is abandoned after 2 min with no `/status` poll;
  - the page shows "unavailable" at 10 min but keeps polling;
  - a live state clears 60 min after `/live`;
  - `/live` with no request pending means "live, waiting for a visitor".
- **Cross-origin:** only `https://arubad.github.io` may call `/request`, `/status`, `/lead` and `/event`. The
  signed endpoints take no cross-origin calls.
- **Secrets** (Wrangler secrets only, never in the repo): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and
  `DEMO_SHARED_SECRET`.
- **Visitor privacy:**
  - no visitor IP, user agent or fingerprint is sent to Telegram or stored beyond rate-limit counters, which are
    keyed by a salted hash of the IP and expire within the hour;
  - lead emails go to Telegram only and are never stored;
  - no third-party analytics on the page.
- **Telegram messages:** plain text only (no `parse_mode`), so visitor text cannot inject formatting or links.
- **Visitor-facing copy:** use these strings exactly:
  - waiting: `Trying to contact the owner to set up the demo tunnel…`;
  - video link: `Watch the pre-recorded project instead`;
  - after 10 min: `The owner couldn't be reached right now and will contact you soon`;
  - busy: `A demo is in progress, try again in a bit`;
  - live banner: `The live demo is ready` with the button `Open the live demo`;
  - the notice line: `The owner is notified of your request and of what you do on this page (for example, that you watched the video).`
- **Copy in this repo:** `demo-worker/` must never reach the HF Space. Task 1 adds `"demo-worker/**"` to
  `IGNORE_PATTERNS`, the same kind of one-line change as plan 2, Task 6. Flag it in the handoff.
- **Owner steps:** the owner does Cloudflare sign-in (`wrangler login`), BotFather, `wrangler secret put` and
  pushing the portfolio. Each portfolio push needs the owner's yes, per the portfolio-site skill.

## Review Focus

1. **Two visitors clicking within the same second:** exactly one gets `requested`, the other `busy` (Task 2,
   `two requests race`, run through the Durable Object wrapper).
2. **A visitor polling with someone else's visitor id, or none:** never receives the URL (Task 2, `url only for
   the requester`).
3. **A replayed or tampered signed call:** a stale timestamp, a changed body or a wrong secret is refused with 401,
   and the state is unchanged (Task 3, `signature refusals`).
4. **Telegram down or slow:** visitor-facing endpoints still answer within the request, and Telegram errors are
   logged, not raised (Task 3, `telegram failure does not break request`).
5. **A bot hammering `/request` and `/lead`:** after the limits (5 requests and 3 leads per IP per hour) it gets
   429, and Telegram gets no extra messages (Task 3, `rate limits`).

---

### Task 1: Worker scaffold and the deploy ignore

**Files:**
- Create: `demo-worker/package.json`, `demo-worker/wrangler.toml`, `demo-worker/tsconfig.json`,
  `demo-worker/vitest.config.ts`, `demo-worker/src/index.ts` (a stub answering 404), `demo-worker/README.md`
- Modify: `deploy_to_hf.py` (add `"demo-worker/**",`), `backend/tests/test_deploy_isolation.py` (add
  `"demo-worker/src/index.ts"` to `IGNORED`)
- Modify: `.gitignore` (`demo-worker/node_modules/`, `demo-worker/.wrangler/`)

**Interfaces:**
- Produces:
  - **`wrangler.toml`:**
    - Worker name `roadmap-tutor-demo`, with `main = "src/index.ts"` and a `compatibility_date` set to the build
      day;
    - one Durable Object binding `COORD` → class `Coordinator`, with a `[[migrations]]` entry using
      `new_sqlite_classes = ["Coordinator"]`;
    - vars `ALLOWED_ORIGIN = "https://arubad.github.io"`.
  - **`package.json`:** pinned exact versions of `wrangler`, `typescript`, `vitest` and
    `@cloudflare/workers-types`. Scripts: `test` (`vitest run`), `deploy` (`wrangler deploy`), and `chat-id`
    (`node scripts/chat-id.mjs`, which prints the chat id from `getUpdates` using `TELEGRAM_BOT_TOKEN` from the
    environment).
  - **`README.md`:** the owner's setup steps:
    1. Create the bot with BotFather and message it once.
    2. `npm run chat-id`.
    3. `npx wrangler login`.
    4. `npx wrangler secret put` for each of the three secrets.
    5. `npm run deploy`.
    6. Put the `*.workers.dev` URL into `~/RoadmapTutor/demo/demo.env` and into the waiting page's `WORKER_URL`.

- [ ] **Step 1: Write the failing test.** Add `"demo-worker/src/index.ts"` to `IGNORED` in
  `backend/tests/test_deploy_isolation.py`.
- [ ] **Step 2: Run it.** Run `backend/venv/bin/python -m pytest backend/tests/test_deploy_isolation.py -q`.
  Expected: FAIL.
- [ ] **Step 3: Implement.** Create the scaffold and add the ignore line. Then run
  `cd demo-worker && npm install && npx tsc --noEmit && npm test`. A placeholder test `stub answers 404` should
  pass.
- [ ] **Step 4: Run it.** Run the deploy test again. Expected: PASS.
- [ ] **Step 5: Commit**
  ```bash
  git add demo-worker/package.json demo-worker/package-lock.json demo-worker/wrangler.toml demo-worker/tsconfig.json demo-worker/vitest.config.ts demo-worker/src/index.ts demo-worker/README.md demo-worker/scripts deploy_to_hf.py backend/tests/test_deploy_isolation.py .gitignore
  git commit -m "Demo worker: scaffold; keep it out of the HF Space"
  ```

### Task 2: The coordinator state machine

**Files:**
- Create: `demo-worker/src/machine.ts`, `demo-worker/src/coordinator.ts` (the Durable Object)
- Test: `demo-worker/test/machine.test.ts`, `demo-worker/test/coordinator.test.ts`

**Interfaces:**
- Produces:
  - **The state:**
    ```ts
    type Phase = "idle" | "requested" | "live" | "live_waiting";
    type State = { phase: Phase; requestNo: number; visitor?: string; requestedAt?: number; lastPollAt?: number;
                   liveAt?: number; url?: string; signinDeadline?: string; budgetUsd?: number;
                   tgMessageId?: number; lines: { at: number; text: string }[] };
    type Effect = { kind: "notify"; text: string } | { kind: "summary" };  // notify = a new, buzzing message
    ```
    `summary` means "edit the summary message to show `lines`".
  - **Visitor transitions:** each is a pure function `(s: State, now: number, …) => { state, reply, effects }`.
    - `request(s, now, newVisitorId)`:
      - `idle` → `requested`. This increments `requestNo`, adds the line `requested: run ./demo up within 10 min`,
        and emits a `notify` (`Live demo request #N`) plus a `summary`.
      - `live_waiting` → `live` for this visitor, with the line `visitor arrived; demo already live`.
      - `requested` or `live` reply `{status: "busy"}`.
    - `status(s, now, visitor)`:
      - updates `lastPollAt` when `visitor === s.visitor`;
      - replies `{status: phase-for-visitor, requestedAt, elapsedS}`, plus `url` and `signinDeadline` only when the
        phase is `live` and the visitor matches;
      - replies `busy` to any other visitor while one is held, and `idle` otherwise.
    - `event(s, now, visitor, type)`, where `type` is `video_started | video_finished | page_closed |
      banner_clicked`:
      - appends a readable line (`started the walkthrough video`, …) when the visitor matches, and ignores it
        otherwise;
      - `page_closed` while `requested` acts like `tick`'s abandonment.
  - **Owner transitions** (signed, from plan 2):
    - `live(s, now, body)`: `requested` → `live`, or `idle` → `live_waiting`. Adds the line `demo live (you ran
      ./demo up)`.
    - `progress(s, now, line)` appends the line.
    - `offline(s, now, body)` adds the last line `demo ended: <reason> · spent $X.XX · month $Y.YY of $10`, emits a
      `summary`, and resets to `idle`, keeping `requestNo`.
  - **`tick(s, now)`**, run by the Durable Object alarm every 60 s while not idle:
    - in `requested`, after 2 min with no poll, emits `notify` `Visitor left before the demo (#N)` and resets to
      `idle`;
    - in `requested`, after 30 min, it resets with the line `request expired`;
    - in `live` or `live_waiting`, after 60 min from `liveAt`, it resets with the line `cleared: no /offline
      received`.
  - **The Durable Object `Coordinator`:** applies one transition at a time, stores `State` in its SQLite storage,
    runs the effects through `telegram.ts` (Task 3), and sets or clears the alarm.

- [ ] **Step 1: Write the failing tests** in `machine.test.ts`, with plain objects and a fixed `now`. One test per
  transition and branch above, including:
  - `url only for the requester`;
  - `live before request then visitor arrives`;
  - `abandon after 2 min without poll`;
  - `poll keeps request alive past 2 min`;
  - `request expires at 30 min`;
  - `live clears at 60 min`;
  - `offline resets and keeps requestNo`;
  - `events from another visitor are ignored`.

  In `coordinator.test.ts`, with a fake storage and a fake Telegram: `two requests race` (two concurrent
  `request` calls) gives exactly one `requested` and one `busy`.
- [ ] **Step 2: Run them.** Run `cd demo-worker && npx vitest run test/machine.test.ts test/coordinator.test.ts`.
  Expected: FAIL.
- [ ] **Step 3: Implement** the machine as pure code with no Cloudflare imports. Serialize transitions in
  `Coordinator` with `blockConcurrencyWhile`.
- [ ] **Step 4: Run them.** Run `cd demo-worker && npm test && npx tsc --noEmit`. Expected: PASS.
- [ ] **Step 5: Commit**
  ```bash
  git add demo-worker/src/machine.ts demo-worker/src/coordinator.ts demo-worker/test
  git commit -m "Demo worker: coordinator state machine with request, live, abandonment and expiry"
  ```

### Task 3: HTTP layer, signing, rate limits and Telegram

**Files:**
- Create: `demo-worker/src/http.ts`, `demo-worker/src/sign.ts`, `demo-worker/src/telegram.ts`,
  `demo-worker/src/limits.ts`
- Modify: `demo-worker/src/index.ts` (routes everything to the one `Coordinator` instance, `idFromName("main")`)
- Test: `demo-worker/test/http.test.ts`, `demo-worker/test/sign.test.ts`, `demo-worker/test/telegram.test.ts`

**Interfaces:**
- Consumes: the `machine` transitions and `Coordinator` (Task 2).
- Produces:
  - **`sign.verify(secret, ts, method, path, bodyText, signature, nowS) => boolean`**, using Web Crypto HMAC and a
    constant-time compare. It is false when `|nowS - ts| > 60`.
  - **Public routes:**
    - `POST /request` answers `{visitor, status}`. The visitor id is 16 random bytes, hex-encoded.
    - `GET /status?visitor=` answers per `machine.status`.
    - `POST /lead {email, note?}` validates the email (at most 254 characters and one `@` with a dot after it) and
      a note of at most 500 characters. It sends `notify` `Email from demo visitor: <email>\n<note>` and answers
      `{ok: true}`. Anything else is 400.
    - `POST /event {visitor, type}` accepts a `text/plain` body too, so `navigator.sendBeacon` works with no
      preflight.
  - **CORS:** `OPTIONS` answers preflights for the public routes with `Access-Control-Allow-Origin:
    https://arubad.github.io`. Any other `Origin` gets 403 on the public routes.
  - **Signed routes:** `/live`, `/progress` and `/offline` answer 401 when unsigned or stale, and 400 on a bad body.
  - **`limits.allow(storage, key, max, windowS, nowS) => boolean`:** a counter keyed by `sha256(salt + ip)`, where
    the salt is generated and stored once. Limits: `/request` 5 per hour, `/lead` 3 per hour, `/event` 60 per hour
    per visitor. Over the limit answers 429.
  - **`telegram.ts`:**
    - `send(text, {silent}) => messageId | null` calls `sendMessage` with no `parse_mode`;
    - `edit(messageId, text)` calls `editMessageText`;
    - both catch and log every error and never throw;
    - the summary text is `Live demo request #N · HH:MM`, then the last 40 lines as `HH:MM  text`, kept under
      4,000 characters;
    - times use the `Europe/London` time zone unless the `OWNER_TZ` var is set. *Builder: set `OWNER_TZ` to the
      owner's zone in `wrangler.toml`, for example `Asia/Kolkata` if that's where they are. Ask them.*

- [ ] **Step 1: Write the failing tests.**
  - `sign.test.ts`: `matches the plan 2 vector` (the value in Global Constraints), `rejects stale timestamp`,
    `rejects changed body`.
  - `http.test.ts`, calling the Worker's `fetch` with a fake Durable Object namespace and a mocked `fetch` for
    Telegram:
    - `signature refusals`: a stale timestamp, a tampered body and a wrong secret each give 401 and leave the
      state unchanged;
    - `cors only for the portfolio`;
    - `sendBeacon text/plain event accepted`;
    - `lead validation`;
    - `rate limits`: the 6th request from one IP in an hour gives 429, with no extra Telegram call;
    - `telegram failure does not break request`: Telegram answers 500, and `/request` still answers 200 with
      `requested`.
  - `telegram.test.ts`: `summary keeps last 40 lines under 4000 chars`, `no parse_mode sent`.
- [ ] **Step 2: Run them.** Run `cd demo-worker && npm test`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them.** Run `cd demo-worker && npm test && npx tsc --noEmit`. Expected: PASS.
- [ ] **Step 5: Commit**
  ```bash
  git add demo-worker/src demo-worker/test
  git commit -m "Demo worker: routes, signed owner calls, rate limits, Telegram summary"
  ```

### Task 4: The portfolio waiting page and card

**Files** (in the portfolio clone, `~/Projects_clone_arubad/Arubad.github.io`; run `git pull --ff-only` first):
- Create: `demo/roadmap-tutor/index.html`, self-contained with inline CSS and JS
- Modify: `index.html` (one new project card in `<section id="projects">`, after the "SDE TUTOR AGENT" card)
- Test: `demo/roadmap-tutor/page.test.mjs`, run with `node --test` against the page's logic, which is extracted as
  a pure `nextView(status, now, videoPlaying, requestedAt)` function at the top of the page script, under a
  `// <logic>` marker the test slices out

**Interfaces:**
- Consumes: the Worker's public routes (Task 3), with `WORKER_URL` a constant at the top of the page script.
- Produces:
  - **Constants:** `VIDEO_ID = ""`, for the owner's unlisted video. When empty, the video area shows "Walkthrough
    video coming soon" and the README link. `README_URL = "https://github.com/Arubad/SDE_agent#roadmap-tutor-platform"`.
  - **`nextView(status, nowMs, videoPlaying, requestedAtMs)`** returns one of these views:
    - `waiting`, under 10 min;
    - `unavailable`, at 10 min or more with the request still pending;
    - `busy`;
    - `banner`, when live and the video is playing;
    - `redirect`, when live and the video isn't playing;
    - `error`.
  - **The page's behaviour:**
    - `POST /request` on load. `visitor` is kept in `sessionStorage`, so a reload re-polls instead of requesting
      again.
    - It polls `/status` every 4 s in every view except `redirect`.
    - It shows the exact copy from Global Constraints and the notice line.
    - The "watch instead" link reveals a `youtube-nocookie.com` embed driven by the YouTube IFrame API, so the page
      knows when the video plays and ends. It posts `video_started` and `video_finished` events, and
      `banner_clicked`.
    - On `pagehide` it sends `navigator.sendBeacon` for `page_closed`.
    - In `unavailable` and `busy`, an email form posts to `/lead` and confirms with "Thanks, the owner will be in
      touch."
    - On `redirect`, it runs `location.replace(url)`.
    - **The banner's countdown:** while the banner shows, it counts down to `signinDeadline`, for example "Open
      within 8:42". At zero it shows the `unavailable` copy and the email form. Add the test `banner past sign-in
      deadline becomes unavailable` to Step 1.
  - **Style:** the portfolio's look, with its CSS variables (`--bg #05070D`, `--panel #0B1020`, `--text #EAF0FF`,
    `--muted #8D97B5`, `--a #5BD1FF`), its fonts (Unbounded for headings, Geist, Geist Mono for the elapsed timer)
    and pill buttons (`.btn`). Mobile-first, with no layout shift when the banner appears.
  - **The card:** the same markup pattern as its neighbours (`<a … class="card">`, with `idx`, `heat` and `h3`).
    Title `ROADMAP TUTOR · LIVE DEMO`; text "Paste a learning roadmap; agents ingest it and a tutor teaches from it.
    Request a live session on my laptop."; tags `LangGraph · MCP · Qdrant · Live on request`;
    `href="demo/roadmap-tutor/"`; no `target=_blank`.

- [ ] **Step 1: Write the failing test.** In `page.test.mjs`, one assertion per `nextView` branch, including:
  - `unavailable at exactly 10 minutes`;
  - `banner not redirect while video plays`;
  - `redirect when live and no video`;
  - `busy wins regardless of time`.
- [ ] **Step 2: Run it.** Run `node --test demo/roadmap-tutor/page.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement** the page and the card.
- [ ] **Step 4: Verify.** Check, in order:
  1. `node --test` passes.
  2. `node --check` passes on the extracted page script and on the last `<script>` of `index.html`.
  3. Serve the clone with `python3 -m http.server 8765 --bind 127.0.0.1`, set `WORKER_URL` temporarily to a local
     stub (a 20-line Node HTTP server answering `/request` and `/status` from a scripted sequence), and load the
     page in headless Brave (`--dump-dom`). The waiting copy renders, and after the scripted `live` the page
     redirects.
  4. Restore `WORKER_URL`, and stop both servers.
- [ ] **Step 5: Commit in the portfolio repo.** Don't push; Task 5 covers that.
  ```bash
  git add demo/roadmap-tutor/index.html demo/roadmap-tutor/page.test.mjs index.html
  git commit -m "Live demo: waiting page and project card"
  ```

### Task 5: Deploy and an end-to-end run (with the owner)

- [ ] **Step 1: Owner setup.** The owner follows `demo-worker/README.md`: BotFather, `npm run chat-id`,
  `wrangler login`, the three `wrangler secret put` commands, and `npm run deploy`. Don't type the owner's
  tokens; the owner pastes them into the Wrangler prompts. Then put the deployed URL into the waiting page's
  `WORKER_URL` (commit in the portfolio repo) and into `~/RoadmapTutor/demo/demo.env` together with `DEMO_SHARED_SECRET`.
- [ ] **Step 2: Signed smoke test.** From the laptop, send `/live`, `/progress` and `/offline` with the plan 2 host
  client (`backend/tutor/demo/worker_client.py`) against the deployed Worker. Check the 200 answers, and that the
  owner's Telegram shows one summary message that updates.
- [ ] **Step 3: Push the portfolio**, only after the owner says yes to this push. Record `git rev-parse
  origin/main` first, push, then poll `https://arubad.github.io/demo/roadmap-tutor/?v=N` until it serves the new
  page.
- [ ] **Step 4: End to end.** The owner opens the live card on their phone, on mobile data:
  1. The Telegram message arrives.
  2. The owner runs `./demo up` (plan 2) and the phone is redirected and signed in.
  3. On a second try, the owner starts the video first; the banner appears instead of a redirect.
  4. On a third try, the owner closes the tab before starting; a "Visitor left before the demo" message arrives
     within about 2 minutes.
  5. Afterwards, `./demo status` shows nothing running.
- [ ] **Step 5: Docs.** Add the Worker and the waiting page to `docs/platform/demo.md` (from plan 2), with a
  diagram of the flow, the owner's setup, and how to change the video id or the copy.
  ```bash
  git add docs/platform/demo.md
  git commit -m "Docs: the demo Worker, Telegram and the waiting page"
  ```

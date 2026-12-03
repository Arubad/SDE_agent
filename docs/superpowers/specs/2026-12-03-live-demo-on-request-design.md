# Live demo on request: design

Date: 2026-12-03. Status: draft for the owner's review.

## Intent and why

The roadmap tutor cannot be hosted for free: it needs Postgres, Qdrant, SearXNG, a headless browser and paid model
calls. It runs on the owner's laptop. The owner wants visitors to their portfolio (arubad.github.io), mostly
recruiters, to try the whole platform anyway, not a recording. The visitor should see what makes the project
interesting, the orchestration behind ingestion and tutoring, not only a chat box.

So a visitor requests a demo from the portfolio, the owner gets a phone notification and starts the app on the
laptop by hand, and the visitor is sent into the running app for a limited time.

## What the visitor experiences

1. On the portfolio's project card for the tutor, the visitor clicks **Try the live demo**. It opens
   `arubad.github.io/demo/roadmap-tutor/`, a waiting page: "Trying to contact the owner to set up the demo
   tunnel…", with elapsed time. The owner's phone gets a Telegram message.
2. Right from the start, a link under it reads **Watch the pre-recorded project instead**. It plays the owner's
   walkthrough video (an unlisted YouTube video, embedded; a placeholder until the owner provides the link) on the
   same page, so the visitor can watch while waiting and the page keeps watching for the demo.
3. The owner runs `./demo up` on the laptop. Within about a minute of it becoming healthy, the waiting page shows
   it:
   - **If the video isn't playing,** the page switches to "Live" and redirects the visitor into the app, already
     signed in.
   - **If the video is playing,** a prominent banner says "The live demo is ready" with an **Open the live demo**
     button, so the video is not cut off mid-sentence. *Owner's request: the page reflects the demo coming up while
     they watch; not yanking them out of the video is my call.*
4. The app opens with the Kubernetes roadmap ready, so the visitor can start a tutor session immediately. They can
   also add one roadmap of their own and watch it being ingested in the live ingestion feed (below) while using the
   tutor on the Kubernetes roadmap.
5. A countdown shows the time left (45 minutes from sign-in) and the remaining budget. At zero, or when the budget
   is spent, the demo ends: the app says so, and `./demo up` tears everything down and resets.
6. **If the owner does not start within 10 minutes,** the waiting message changes to "The owner couldn't be
   reached right now and will contact you soon". The video stays (and is offered first if not yet watched), along
   with the README link and "Leave your email so the owner can reach you". The email goes to the owner's Telegram
   chat and is stored nowhere else. The owner follows up personally; when the visitor comes back later, the normal
   flow runs. If the owner starts the demo after the 10 minutes and the visitor still has the page open, the page
   still shows it (step 3).
7. **If a demo is already in progress,** a second visitor sees "A demo is in progress, try again in a bit" with the
   video and the same email option.
8. The page tells the visitor, in one line, that the owner is notified of their request and of what they do on
   this page (for example, that they watched the video). It never collects anything else about them.

## Goals

- A visitor gets from "Live" to a signed-in app with no passcode to type.
- Everything in the app is available to the visitor: adding a roadmap, ingestion, tutor sessions, quizzes, Q&A,
  web research ("Teach me something new"), approvals, the timeline, exports.
- The live ingestion feed shows every orchestration step as it happens.
- Spend never exceeds **$1 per demo** or **$10 per calendar month** across all demos.
- The owner's own data (sessions, memory, facts, approvals, OAuth grants, roadmaps other than the Kubernetes
  snapshot) is never visible to a visitor.
- Free to run, apart from model spend.

## Non-goals

- Always-on availability. The demo exists only while the owner's laptop is on and the owner has run `./demo up`.
- More than one visitor at a time.
- Keeping a visitor's data after the demo.
- Remote start from the phone (the owner explicitly rejected a background helper on the laptop).
- Changing the Hugging Face Space (`app.py`, `deploy_to_hf.py`, `requirements.txt`, `backend/server.py`,
  `backend/mcp_server.py`, `backend/agent/*` stay as they are).

## Anti-goals (failure even if it technically works)

- **Leaking the owner's credentials:** a visitor ever holding the owner's `PREMIUM_PASSCODE`, an OAuth token for
  the owner's MCP servers, or the Telegram bot token.
- **A forgotten demo:** a demo left reachable after its time limit because a teardown step failed silently.
- **Spam:** the Telegram chat flooded by bots hitting the request endpoint.
- **A dead-end waiting page:** a visitor left staring at "waiting…" forever with no fallback.
- **A service to babysit:** anything on the laptop the owner must keep running when no demo is in progress.

## Decisions the owner made

| Decision | Choice |
|---|---|
| What visitors can do | Everything, including adding their own roadmap |
| Ingestion view | A live feed, one line per step (mockup "A") |
| Owner notification | Telegram bot push |
| Starting a demo | By hand: `./demo up` at the laptop. No background helper |
| Public address | Tailscale Funnel (free, stable `*.ts.net` HTTPS address) |
| Handoff to the app | Redirect, never embed |
| Waiting page location | On the portfolio (approach 1 below) |
| Spend limits | $1 per demo, $10 per month |
| Instant start | Demo opens with the Kubernetes roadmap already ingested |
| One roadmap per visitor | Yes |
| Separate demo data, wiped after each demo | Yes |
| Owner unavailable or a demo running | Email option, sent only to Telegram; embedded walkthrough video plus README link |
| The walkthrough video | Offered from the start of the wait ("watch the pre-recorded project instead"); the page keeps waiting for the demo meanwhile |
| After 10 minutes with no demo | "The owner will contact you soon", the video, and the email option |
| Owner's view of the page | The Telegram bot reports a summary of what happens on the waiting page and in the demo |

## Approaches considered

All approaches need an always-on piece between the portfolio and the laptop: a static page cannot know when the
laptop comes online, and calling Telegram from the page would expose the bot token. That piece is a free Cloudflare
Worker. The choice was where the waiting page lives.

1. **Waiting page on the portfolio, Worker as an API (chosen).** The visitor stays on arubad.github.io until the
   redirect, which is what the owner asked for. Two deployables (portfolio, Worker), and the Worker must allow
   cross-origin calls from arubad.github.io only.
2. **The Worker serves the waiting page.** One deployable and almost no portfolio change, but the visitor leaves
   the portfolio at once for an unfamiliar `workers.dev` address. Not chosen.
3. **No Worker** (a form service for the notification and a public status file updated by the laptop). It cannot
   hand the link and sign-in privately to one visitor. Ruled out.

The tunnel was chosen separately. Cloudflare quick tunnels (`trycloudflare.com`, what `compose.tunnel.yaml` uses
today) are documented as not supporting server-sent events, and both the tutor's turns and ingestion progress
stream over SSE. Tailscale Funnel supports them and keeps one stable address. ngrok's free plan shows every browser
visitor a warning page first. An owned domain with a named Cloudflare tunnel remains a later option and changes
nothing else in this design.

## The parts

### 1. Portfolio: the waiting page and the card

- A new static page at `demo/roadmap-tutor/index.html` in the portfolio repo, styled like the portfolio, with no
  build step (the site is plain GitHub Pages; `.nojekyll` stays).
- The existing "SDE TUTOR AGENT" card keeps linking to the Hugging Face Space. A new card (or a second link on the
  tutor's card) labelled **Try the live demo** opens the waiting page. *Builder's call: which of the two; the owner
  can change the wording.*
- The page states:
  - **waiting:** "trying to contact the owner…", elapsed time, and the "watch the pre-recorded project instead"
    link;
  - **live:** redirect, or the "live demo is ready" banner while the video plays;
  - **unavailable:** after 10 minutes, "the owner will contact you soon";
  - **busy:** another demo is running;
  - **ended** and **error**.

  Each state has text that makes sense to a recruiter with no context, and the page keeps polling in every state
  except ended.
- The video is available in every state except live-and-redirecting. The unavailable and busy states also show
  the README link and the email form.
- The page reports a few coarse activity events to the Worker (part 2): video started, video watched to the end,
  page closed, and the live banner clicked. Nothing else: no fingerprinting, no third-party analytics.

### 2. The Cloudflare Worker

The always-on coordinator. Its state is a small record: `idle`, `requested` (by one visitor), `live`, `ended`.

| Endpoint | Caller | Does |
|---|---|---|
| `POST /request` | Waiting page | If idle: records the request under a new random visitor id, sends the Telegram ping, returns the visitor id. If not idle: returns `busy`. |
| `GET /status?visitor=<id>` | Waiting page (polls every few seconds) | Returns the state. When live, and only for the visitor id that made the request, also returns the app URL with a one-time sign-in ticket. |
| `POST /lead` | Waiting page | Validates an email (and an optional short note), forwards it to Telegram, stores nothing. |
| `POST /event` | Waiting page | One coarse activity event for the visitor's request (video started, watched to the end, page closed, banner clicked), from a fixed list. Updates the owner's Telegram summary (part 3). |
| `POST /progress` | `./demo up` | Signed. Demo milestones for the Telegram summary: visitor signed in, roadmap added, ingestion finished, budget or time running out, and spend so far. |
| `POST /live` | `./demo up` | Signed with the shared secret. Sets the state to live and stores the URL and ticket for the requesting visitor. |
| `POST /offline` | `./demo up` / `./demo down` | Signed with the shared secret. Clears everything back to idle. |

- **Secrets** (Worker secrets, never in the repo): the Telegram bot token, the owner's Telegram chat id, and the
  shared secret that `./demo` uses to sign `/live` and `/offline`. Signed requests carry a timestamp and are
  rejected when stale, so a captured request cannot be replayed later.
- **Cross-origin:** only `https://arubad.github.io` may call the public endpoints.
- **Spam limits:** at most one Telegram ping per request window (a new request while one is pending pings
  nothing), a per-IP limit on `/request` and `/lead`, and a cap on lead length. Exact numbers are the builder's.
- **Expiry:** as in part 4a.
  - A `requested` state ends after 30 minutes, or after 2 minutes without a poll.
  - A `live` state clears 60 minutes after `/live`, even if `/offline` never arrives.
- **Storage:** the one-visitor lock and the live handoff need consistent reads. Workers KV is eventually
  consistent (two visitors could both see "idle"), so a Durable Object, which the free plan includes, is the
  intended store. *Builder: confirm the free-plan terms when building; fall back to KV only with a documented
  reason.*

### 3. Telegram

- The owner creates the bot with BotFather and gives the Worker its token and their chat id.
- **One message per request, kept up to date.** The Worker sends one message when a visitor requests a demo, then
  edits that same message as things happen, so the chat holds one readable summary per visitor instead of a flood.
  For example:
  ```
  Live demo request #12 · 14:05
  14:05  requested: run ./demo up within 10 min
  14:06  started the walkthrough video
  14:09  demo live (you ran ./demo up)
  14:09  visitor signed in
  14:12  added roadmap "System design basics", ingesting
  14:24  ingestion finished: 31 resources, 412 chunks
  14:54  demo ended: time limit · spent $0.71 · month $3.40 of $10
  ```
- **Notifications that need you:** a new request, a new email lead, and "visitor left before the demo" are sent as
  fresh messages, so the phone buzzes. All other updates are silent edits.
- **The end of the summary:** the last line says how the request ended: demo ended (time, budget or by you),
  visitor left before the demo, or no demo after 10 minutes and the visitor left their email or not.
- **Content:** only what the page and the demo report (part 1's activity events and part 4's milestones), never
  the visitor's IP or browser details. Lead emails appear only in their own message.

### 4. `./demo up` and `./demo down`

A script in this repo, run by the owner in a terminal. `./demo up` stays in the foreground for the whole demo;
nothing runs when no demo is in progress.

`./demo up`:
1. Refuses to start if this month's demo spend (from a small local ledger file outside the demo data, git-ignored)
   is already $10 or more. Otherwise the demo's budget is `min($1, $10 − month's spend)`.
2. Starts the demo stack: a separate Compose project with its own volumes and its own port, restored from the
   demo snapshot (part 5). The owner's own stack can keep running.
3. Waits for `/api/health`.
4. Starts Tailscale Funnel for the demo port only.
5. Mints one visitor pass and its one-time sign-in ticket (part 5) and posts the URL and ticket to the Worker's
   `/live`.
6. Prints the status and the countdown, and the running spend, until the demo ends: at the 45-minute limit after
   sign-in, when the budget is spent, or on Ctrl+C. Meanwhile it posts the demo milestones to the Worker's
   `/progress` for the Telegram summary (it reads them from the demo app's API).
7. Teardown, on every exit path including errors: Worker `/offline`, Funnel off, demo stack down with its volumes
   removed, the demo's spend appended to the ledger. A teardown step that fails is printed loudly and retried; the
   script exits non-zero if anything could not be torn down.

`./demo down` runs the same teardown by itself, for when the terminal was closed or the laptop slept.
`./demo snapshot` builds the demo snapshot (part 5). `./demo status` shows what is running.

### 4a. The timeline of one demo (my call, from the builder check)

There is one authoritative clock: `./demo up`'s. The Worker's expiries only stop a lost demo from looking live.

| Moment | What happens |
|---|---|
| Visitor requests | The Worker records the request; the page waits. At 10 minutes the page shows "unavailable" but **keeps polling**. The request stays valid for 30 minutes from the request, so a demo started at minute 12 still reaches the visitor if their page is open. |
| `./demo up` with a request pending | Goes live for that visitor. |
| `./demo up` with no request pending | Goes live and waits for the first visitor. This is useful for a time agreed with a visitor who left their email: the visitor opens the page at that time and is let in at once. The ping still reaches the owner. |
| Visitor leaves before the demo starts | The page polls while open. A request with no poll for 2 minutes is abandoned: the lock is released for other visitors, and the Telegram summary gets "visitor left before the demo". That update is sent as a **notifying** message, not a silent edit, so the owner doesn't start a demo for nobody. A "page closed" beacon ends the request sooner when the browser sends one, but the 2 minutes without polling is the rule, since beacons are unreliable on phones. |
| Sign-in ticket | Valid, for one use, until the 10-minute sign-in window closes, not for "a few minutes". So a visitor watching the video can still click "Open the live demo" later. While the banner shows, it counts down the time left to open the demo. |
| Live, but nobody signs in | 10 minutes after going live with no sign-in (no visitor arrived, or the visitor closed the tab and never used the ticket), `./demo up` ends the demo itself. |
| Visitor signs in | The 45-minute countdown starts. The app's banner and `./demo up` show the same end time, which `./demo up` sets. |
| End | At the 45-minute mark, when the budget runs out, or on Ctrl+C. |
| Safety net | The Worker clears a live state on its own 60 minutes after `/live` (10-minute sign-in window, 45 minutes, 5 minutes of margin), even if `/offline` never arrives. |

### 5. The app's demo mode

A `DEMO_MODE` setting for the demo stack. In demo mode:

- **Sign-in:**
  - The owner's `PREMIUM_PASSCODE` is not set in the demo stack and is not accepted. The only credential is
    a visitor pass.
  - `./demo up` creates the pass and a one-time ticket. The redirect carries the ticket in the URL
    fragment, so it never reaches server logs.
  - The web app exchanges the ticket for the pass once and keeps the pass in session storage.
  - A ticket that was already used, or whose sign-in window has closed (part 4a), is refused, so a forwarded link
    is useless.
  - The pass expires when the demo ends.
- **Turned off:**
  - the OAuth authorization server and the public `/mcp/*` endpoints, since their login is the owner's passcode;
  - anything that would show or change the owner's configuration outside the demo database.
  - *Builder: list exactly what Settings shows in demo mode.*
- **Lockout behind Funnel:** the wrong-ticket and wrong-pass lockout needs the visitor's real IP. Behind Funnel,
  `CF-Connecting-IP` is absent. *Builder: confirm which header Tailscale Funnel sets for the client address, and
  trust it only in demo mode.*
- **Spend:**
  - Every model call in the demo (roadmap parsing, the ingestion agent, summaries, tutor turns, research) counts
    against the demo budget.
  - Past the budget, model-calling actions refuse with "This demo's budget is used up". Ingestion steps that
    call no model (crawling, transcripts, chunking, embedding) still finish.
  - The existing per-turn ($0.02) and per-roadmap caps stay.
- **One new roadmap,** however it is created: by adding one, or through the researcher's "Teach me something new"
  approval card (`ingest.create_roadmap` and `ingest.approve_roadmap`). So the limit is enforced where roadmaps are
  created, in both the REST route and the ingest tools, not in one route. A visitor who tries research after adding
  a roadmap still sees the researcher's search and its proposal card. Only the approval is refused, with a plain
  message. *My call, keeping the owner's "one roadmap per visitor" and the $1 budget, which a single roadmap's
  summaries ($0.50) and agent ($0.05) already take half of.*
- **Sign-in is new code in `backend/tutor`:**
  - The current non-public mode refuses any Host that isn't loopback, which includes Funnel traffic.
  - `PUBLIC_MODE` requires `PREMIUM_PASSCODE`.
  - The passcode check in `backend/agent/access.py` belongs to the HF Space and stays untouched.
  - So demo mode is a third mode with its own visitor-pass check, built in `backend/tutor`.
- **Countdown banner:** time left and budget left, visible on every page. At zero it says the demo has ended.
- **Demo snapshot:**
  - `./demo snapshot` copies the owner's ingested Kubernetes roadmap into a demo seed: the roadmap, resources,
    documents, sections and its points in the search index. The index is a single shared Qdrant
    collection (`roadmap_chunks`), so this means the Kubernetes roadmap's points, filtered by roadmap.
  - It copies none of the owner's sessions, memory, facts, approvals, study plans, OAuth grants or other
    roadmaps.
  - The 9 off-topic GitHub READMEs currently in the Kubernetes index are removed before the first snapshot.
  - The snapshot is rebuilt only when the owner runs `./demo snapshot` again.

### 5a. Which keys the demo stack has

The demo stack reads its own settings file (git-ignored, never the owner's `backend/.env`). A visitor never sees a
key, but can use whatever a key unlocks through the app.

| Key | In the demo | Reason |
|---|---|---|
| Anthropic (model) | Yes | Needed; capped at $1 per demo and $10 per month. |
| `YOUTUBE_API_KEY` | Yes | Only its daily quota is at stake. |
| `CONTEXT7_API_KEY` | Yes | Free documentation lookups; only quota at stake. |
| `GITHUB_TOKEN` | A **new** fine-grained token, public repositories only, read-only | The owner's own token may reach private repos, which a visitor could then ask the tutor about. |
| `YTDLP_COOKIES_BROWSER` (the `ytdlp_cookies` transcript route) | Allowed (**owner's decision**, 2026-12-03) | The owner accepts YouTube requests being made as their signed-in account, given the expected handful of visitors. *Builder: `compose.yaml` mounts no browser profile into the API container, so this route likely cannot read the host browser's cookies in Docker. Check, and if it needs extra setup (for example a mounted profile or an exported cookie file), put that in the plan and ask the owner before doing it.* |
| `GEMINI_API_KEY` (the `gemini` transcript route) | Off | It spends money outside the $1 meter and is not Haiku. Videos without captions fall back to local Whisper. |

### 6. The live ingestion feed (for every user, not only demos)

The ingestion progress screen gets a live feed, mockup "A": one line per step, newest at the bottom.

- **Each line:** time, actor (agent, page, playlist, video, PDF, repo, index) and a short result. Examples:
  - "kubernetes.io/…/pods → 3,412 words extracted"
  - "transcript found → split into 6 chapters"
  - "no transcript → transcribing locally"
  - "paywall → skipped"
  - "18 chunks embedded"
- **Agent lines:** the ingestion agent's tool calls appear as they happen, with the tool name and a one-line
  summary (`kb_status`, `web_search`, `peek_page`, `prioritize_pages`, `propose_resource`, `retry_transcript`,
  `replace_url`).
- **Header:** stage markers (Plan → Fetch & transcribe → Chunk & embed → Check gaps → Ready), elapsed time and
  model spend so far. Failures and skips are coloured.
- **Coexisting with today's screen:** the job-count table and resource list stay, collapsed under the feed.
- **Mechanism:**
  - A new append-only event log per roadmap, written by the job handlers, the queue's state changes and the
    agent's tool calls.
  - It is streamed as a new event type on the existing `/api/roadmaps/{slug}/events` stream.
  - A reconnecting page resumes after the last line it saw, with no gaps and no repeats.
  - Events are deleted with their roadmap.
- **Privacy:** a line shows only what the report would show. URLs and titles are fine; page content and model
  prompts are not.

## Constraints

- **No new paid services:** free tiers only (Cloudflare Workers, Tailscale personal plan, Telegram, GitHub
  Pages).
- **Model choice:** model calls stay on Claude Haiku, as today.
- **Existing project rules hold:**
  - HF Space files unchanged;
  - `fastmcp>=3.4,<4` and `mcp<2` pins kept;
  - `backend/.env` never committed;
  - the owner's `postgres` and `tutor` databases never written by the demo.
- **Crawler safety:** the crawler's existing refusal of private and home-network addresses (on every redirect hop)
  stays in force for visitors' URLs. Crawling does come from the owner's home connection; that is accepted.
- **Visitor privacy:** visitor emails are not stored anywhere but the owner's Telegram chat. The Worker keeps no
  visitor data beyond the current demo's random id.

## Success looks like

- A recruiter clicks the card, the owner's phone buzzes, the owner runs one command, and the recruiter is in the
  app, signed in, about a minute after the stack is healthy.
- The recruiter adds a roadmap and watches the agent plan, fetch, transcribe and index it, line by line.
- After 45 minutes, or at $1, the demo ends by itself, and `./demo status` confirms nothing is left running or
  reachable.
- A month of demos never costs more than $10.

## Left to the builder

- **Card:** a new card versus a second link on the existing one; the waiting page's styling.
- **Worker:** its framework and layout, the poll interval, and the rate-limit numbers.
- **Feed:** the exact wording of feed lines and how lines of a job group together.
- **Ticket and pass:** their format and lengths, and how long a ticket stays redeemable.
- **Demo stack:** its port and Compose project name.
- **Script language:** the script may be a Python CLI with a thin `./demo` wrapper.

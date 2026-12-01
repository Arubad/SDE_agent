# Roadmap Tutor: design

## Intent
SDE Mastery Hub is a RAG chatbot over one curated set of SDE resources. This work turns it into a
**roadmap tutor platform**: a learner writes down a roadmap (skills plus whatever links they want to
learn from: articles, docs, course sites with embedded YouTube videos, playlists, PDFs, GitHub repos),
an ingestion engine turns those links into a per-roadmap knowledge base, and a tutor agent takes the
learner through the roadmap session by session: it remembers where they left off, plans, teaches
from their own material plus the web, checks understanding and adapts.

Why: the owner's own use (learning new tech), real usefulness to anyone who runs it, and a portfolio
that shows production-grade agent engineering: tool calling, planning, failure recovery,
orchestration, memory, MCP, browser automation, evals, security, TypeScript, Postgres and Docker.

Note on naming: "tuned to your roadmap" means retrieval-grounded, not model fine-tuning.

## Who and where
- **One user per install, running locally** with `docker compose up` (macOS Apple Silicon is the primary
  dev machine, Linux in CI). No login, no public hosting. Several roadmaps per user.
- The existing Hugging Face Space (`app.py`, `backend/server.py`, `frontend/index.html`) stays live as the
  demo of the original SDE roadmap and must keep working unchanged. Concretely:
  - **Code:** shared modules (`backend/rag/store.py`, `backend/mcp_server.py`, `backend/agent/loop.py`, …) may be
    refactored and generalized as long as the demo behaves the same and the existing test suite and CI stay
    green. Platform-only code lives in new packages; `deploy_to_hf.py` ignores them (and `web/`) so they do
    not ship to the Space.
  - **Data:** the demo's Qdrant Cloud collection `sde_kb_v2` is **read-only** for the platform. The platform
    writes only to its own collection (local Qdrant by default).
  - **README:** one README for the whole project. The HF YAML frontmatter stays at the top, the demo keeps its
    own section, and the platform is documented after it.

## Goals
1. Accept a loosely structured roadmap and build a knowledge base from it, reporting honestly what it
   could and could not ingest.
2. A tutor that resumes each session, offers a recap, follows and adapts an approved study plan,
   teaches with citations, quizzes, reviews code, and can research new tech from the web.
3. Layered memory with privacy controls.
4. MCP everywhere: the platform exposes its own servers and consumes free external ones.
5. Evals for every agentic behaviour, with numbers in the README (including negative results).
6. Visible orchestration: a trace timeline in the app and an OpenTelemetry trace viewer.

## Non-goals
- Multi-user accounts, auth, public hosting, mobile.
- Paid services other than Claude Haiku calls (Gemini only as an opt-in free-tier transcript route).
- Model fine-tuning.
- Changing the HF demo's behaviour.

## Anti-goals (failure even if it "works")
- The agent entering flashcard review on its own.
- Ingestion failures that are silent: every resource and video ends in a reported state.
- Gray-area scraping routes (yt-dlp with cookies, audio download for Whisper) switched on by default.
- Bypassing paywalls, logins, CAPTCHAs or bot protection.
- Personal data or secrets in traces, logs or exported notes unredacted.
- A full eval run costing more than ~$2 of Haiku.
- Breaking the HF Space build (it pins `gradio[mcp]`, so `fastmcp>=3.4,<4` and `mcp<2`).

## Constraints
- Python 3.12 backend, reusing the existing code (`backend/rag`, `backend/agent`, `backend/mcp_server.py`,
  `backend/eval`). The new platform's extra dependencies go in a separate requirements file used only by
  the compose image, so the HF Space's `requirements.txt` is untouched.
- LLM: Claude Haiku 5.5 on Microsoft Foundry for every agent (`backend/core/llm.py`). Known Foundry limits:
  `tool_choice` only `auto`/`none`, no `thinking`/temperature/prefill, structured outputs and `effort`
  supported, append-only history. A deterministic **fake LLM provider** (`LLM_PROVIDER=fake`) is
  required so unit and E2E tests never call a model.
- The dependency pins `fastmcp>=3.4,<4` / `mcp<2` bind the compose image too, so there is one MCP code path.
  Phase 3 must first verify that the pinned `mcp` 1.x has progress notifications, elicitation and the client
  features the gateway needs. If one is missing, that feature is dropped and the README says so; the pin is
  not raised.
- **LangGraph is orchestration only.** Every model call goes through `backend/core/llm.py`, so it gets Foundry
  handling, the fake provider, tracing and prompt caching. Tools run through the gateway. No LangChain
  chat-model or `ToolNode` wrappers.
- Secrets only in `backend/.env` (never committed, never logged).
- Free services only, checked Nov 2026: SearXNG, DeepWiki, arXiv, Wikipedia, Fetch, Playwright MCP and
  Microsoft Learn MCP are free with no account; Context7's free tier was cut in 2026 and is optional;
  GitHub MCP is optional (free token).

## Approaches considered (decided with the owner)
- **Repo:** evolve this repo (chosen; history, evals and demo continuity) vs. a new repo.
- **Orchestration:** keep the hand-written tool loop (`backend/agent/loop.py`) for tool calling **and**
  build the multi-agent tutor as a **LangGraph** graph with a Postgres checkpointer (chosen; shows both
  the mechanics and the framework that job posts name). Rejected: hand-rolled only (no framework, more
  code) and Claude Agent SDK (less of the owner's own orchestration on show).
- **Ingestion orchestration:** a hand-written durable job queue in Postgres (my call: it is mostly
  deterministic work, and a queue with retries, idempotency and resume is a different orchestration skill
  from the LangGraph tutor).
- **Frontend:** React + Vite + TypeScript, served by the Python backend (chosen) vs. Next.js.
- **Sandbox:** one `run_code` tool with two backends: a locked-down local Docker container by default (fast,
  offline, CI-testable) and Google's official Colab MCP server when the user picks it or an exercise needs
  a GPU (chosen) vs. Colab only or Docker only.
- **Eval budget:** ≤ ~$2 per full run (chosen); the README states that the intervals are wider because of it.

## Architecture

### Services (docker compose)
| Service | Role |
|---|---|
| `api` | FastAPI app: REST + SSE, ingestion workers, tutor graph, MCP servers, serves the built web app |
| `web` | React + Vite + TS (dev server in dev; built static files served by `api` otherwise) |
| `postgres` | `pgvector/pgvector:pg16`: app data, job queue, LangGraph checkpoints, memory vectors |
| `qdrant` | Local Qdrant: chunk vectors (dense + BM25 sparse), as today; `QDRANT_URL` may point to cloud |
| `searxng` + `searxng-mcp` | Self-hosted search and its MCP server |
| `playwright-mcp` | Microsoft's Playwright MCP server (headless Chromium) used as the browser |
| `sandbox-runner` | The only service with Docker socket access; launches one fixed sandbox image with fixed flags |
| `phoenix` (profile `observability`) | Arize Phoenix trace viewer (one container, OpenTelemetry-native) |

Everything binds to `127.0.0.1`. Migrations via Alembic.

### Roadmap input
- The user pastes or uploads **Markdown or YAML**. Markdown is loose: headings become stages and skills,
  bullets with URLs become resources, free text becomes goals and notes. A YAML template is documented.
- A planner call turns it into a structured `RoadmapSpec` (stages → skills → resources, guessed
  prerequisites, goals, the user's weekly time). It is shown back for **approval and edits** before
  anything is ingested.
- The original SDE knowledge base becomes the built-in roadmap `sde-mastery`. It is **re-chunked from its
  source documents** (`backend/rag/documents.py` already reconstructs them) into the new parent-child scheme
  in the platform's own collection, so the platform works on day one. The existing retrieval questions still
  apply: their evidence-quote scoring does not depend on how the text is chunked, so v2-flat vs. platform
  parent-child is a fair comparison. The demo's CI gate (hit@5 on `sde_kb_v2`) is unchanged.
- A **second, real roadmap supplied by the owner** is the main test and demo roadmap for the ingestion,
  retrieval and tutor evals. Phase 2 evals wait for it; everything else can proceed without it.

### Ingestion engine (durable job queue)
- A Postgres `jobs` table; workers claim with `FOR UPDATE SKIP LOCKED`. Each job has an idempotency key
  (type + normalized URL + roadmap), attempts, exponential backoff, a dead-letter state, and parent/child
  links so a roadmap's ingestion is a job graph that resumes after a crash.
- Per-domain rate limits; robots.txt respected; crawl limited to the same site, depth ≤ 2 and ≤ 50 pages
  per resource by default (configurable).
- Job types:
  - `fetch_page`: HTTP first; Playwright MCP for JS-rendered pages. Main content to markdown (headings, code
    blocks and tables kept; navigation, ads, banners and footers removed).
  - `discover`: find links worth following, embedded videos (`iframe`, links, playlist URLs), PDFs and
    GitHub repos.
  - `video_meta`: YouTube Data API v3 (free key, optional) for title, description, tags, duration and
    top comments; oEmbed (title/channel only) without a key.
  - `expand_playlist`: playlist items in order.
  - `transcript`: routes in order, each switchable: (1) YouTube captions (on by default, throttled with
    retries); (2) yt-dlp with browser cookies (opt-in); (3) Gemini with the video URL (opt-in, official,
    uses the free quota); (4) local Whisper on the audio (opt-in); (5) none. The README states which
    routes are against YouTube's terms and that users are responsible for following them.
  - `segment_video`: chapters in order: description timestamps → timestamps in top comments → topic-shift
    split of the transcript (local embeddings, no LLM) → whole video as one unit.
  - `pdf`, `github_repo` (README + `docs/`), then `chunk_embed`.
- Every resource and video ends in a reported state. An **ingestion report** gives per-resource status
  and coverage, e.g. "42 videos: 18 creator chapters, 9 comment timestamps, 6 transcript-split, 9 whole;
  transcripts 30/42 (captions 24, Gemini 6)", plus a skipped list (login wall, paywall, bot protection,
  robots.txt).
- Re-check job (on demand or weekly) reports dead or changed links.

### Chunking and retrieval
- Split by heading hierarchy first, keeping a breadcrumb section path ("Primer › Caching ›
  Invalidation"); split long sections at semantic breakpoints (embedding similarity); merge tiny
  fragments; never split code blocks or tables; drop near-duplicates (existing shingle code).
- **Parent-child:** small child chunks (~200–350 tokens) are indexed; the parent section (≤ ~1,500 tokens)
  is stored in Postgres and given to the model as context.
- Video chunks carry timestamps so the tutor can say "watch 12:30–18:00".
- Existing hybrid search (bge-small dense + BM25, RRF in Qdrant) in one collection with a `roadmap_id`
  payload index (Qdrant's multitenancy pattern) and optional `skill_id` filter.

### Tutor (LangGraph)
- A `StateGraph` with a Postgres checkpointer, so a session survives restarts. Nodes:
  - **coordinator**: routes each turn. UI buttons route deterministically; free text is classified by
    a structured-output call into: continue lesson, question, quiz me, exercise, new topic, recap.
  - **session_start**: loads the learner model and the last session summary, shows where the user left
    off, and offers *recap last session / recap an earlier session / warm-up on weak spots / skip*
    (an interrupt that waits for the user's choice).
  - **planner**: builds the study plan from the approved `RoadmapSpec` (topic order from prerequisites,
    sized to the user's weekly time), shows today's plan, and replans when mastery changes. A big replan
    is shown for approval.
  - **teacher**: the existing tool loop (`run_tool_loop`) over MCP tools: roadmap search first, web
    tools for gaps and freshness. Answers cite with labelled sources (**Roadmap** vs **Web**).
  - **assessor**: generates quizzes (structured output), grades answers, updates mastery and weak spots.
  - **exercise**: sets a small coding task, runs the learner's code via `run_code`, and reviews it.
  - **researcher** ("teach me X"): web research → proposed mini roadmap → approval interrupt → enqueue
    ingestion → continue in the tutor.
  - **memory_curator**: runs after each session (see Memory).
- **Modes:** tutor (default), free Q&A, flashcards. **Only the user switches into flashcard mode** (a UI
  toggle). The coordinator's output type does not include it, and a test pins that.
- **Budgets on every run:** max steps, tokens and dollars (configurable); breaching one ends the turn with
  a clear message, never silently.
- **Failure recovery:** tool errors go back to the model as error results with their detail; provider
  outages retry with backoff, then fail visibly; ingestion jobs resume.
- **Knowledge vs web:** when both are used, a check asks whether the web contradicts the roadmap material
  and shows a notice if it does. Good web finds can be proposed as new roadmap resources (approval required).

### Skill map and mastery
- The roadmap is a graph of skills with prerequisite edges. Each skill has a mastery score (0–1, updated
  from quiz and exercise results), weak spots, the next review date and its resources.
- A skill is **locked** until its prerequisites reach 0.7 (default, overridable per skill).
- UI: a graph coloured by mastery (mastered / learning / not started / locked); clicking a skill shows
  its details.

### Memory
| Layer | Content | Where |
|---|---|---|
| Working | Current conversation; older turns compacted into a running summary to stay under a token budget (default 12k) | Graph state |
| Episodic | One summary per session ("Day 3: caching; struggled with write-back") | Postgres |
| Learner model | Mastery per skill, weak spots and misconceptions, preferences (video vs reading, pace), goals, deadline | Postgres |
| Semantic facts | Free-form facts with embeddings for recall | Postgres + pgvector |

- Agents use explicit `remember`, `recall` and `forget` tools (learner MCP server).
- The **curator** after each session writes the episode summary, extracts facts (structured output),
  merges duplicates (similarity ≥ 0.9 updates instead of inserting), replaces contradicted facts while
  keeping provenance, and clears weak spots that mastery has resolved.
- **What consent covers:** learning progress is always stored locally, because the tutor cannot work without
  it: mastery, weak spots, the study plan, session summaries and flashcards. Consent at first run covers
  **personal facts** (the semantic-facts layer and personal preferences or goals beyond the roadmap) and
  **keeping raw chat messages**. If declined, nothing personal is stored and raw messages are dropped when the
  session ends. All features still work.
- **Privacy:** all local; personal data and
  secrets (emails, phone numbers, keys, tokens) are redacted before anything is stored, traced or exported;
  the Memory page lists, edits, deletes and exports everything; raw messages expire after a retention
  period (default 90 days) while summaries stay.

### MCP
- **Own servers** (FastMCP 3.x):
  - `knowledge`: the existing server generalized by roadmap (search, get section, resources, prompts);
  - `learner`: memory, progress, mastery, flashcards;
  - `ingestion`: start a job, status, with **progress notifications**, and **elicitation** for plan
    approval when used from an MCP client.
- These also work from Claude Desktop or Claude Code.
- **MCP gateway (client side):** a registry file lists external servers. The gateway connects, lists
  tools, namespaces them (`web.search`, `docs.context7.*`), applies a per-agent allow-list, timeouts and the
  injection guard, and shows health in Settings. Each server can be switched off.
- **External servers:**
  - SearXNG MCP (search);
  - Fetch (official; page to markdown);
  - Playwright MCP (browser);
  - DeepWiki (remote, no auth; GitHub repos);
  - arXiv;
  - Wikipedia;
  - Microsoft Learn (remote, no auth);
  - Context7 (optional key);
  - GitHub MCP (optional token);
  - Colab MCP (optional, exercises).

### Code sandbox
- `run_code(language, code, stdin?, backend?)`, supporting Python and JavaScript.
- **Docker backend** (default) runs with:
  - no network, 256 MB memory, 0.5 CPU, pids ≤ 64;
  - read-only root and a 64 MB tmpfs;
  - a non-root user, all capabilities dropped, `no-new-privileges`;
  - a 10 s wall-clock limit and output capped at 64 KB.
- Only `sandbox-runner` holds the Docker socket, and it runs a fixed image with fixed flags. The threat
  model is written down in the docs.
- **Colab backend:** via the official Colab MCP server when the user has a notebook open and picks Colab,
  or the exercise needs a GPU. It is slower and not covered by CI.
- Escape tests run in CI: network access, a fork bomb, filesystem writes, an infinite loop and a memory bomb.

### Flashcards, calendar, notes
- Cards come from weak spots and missed quiz questions automatically; scheduling uses FSRS (open-source
  `fsrs` package). **Reviews happen only in the user-toggled flashcard mode;** the UI shows a due-count badge.
- **Calendar:** the study plan as an `.ics` file using the user's study days, times and minutes per day.
- **Notes:** one markdown file per session (frontmatter, `[[wikilinks]]` between skills; Obsidian-friendly)
  written to an export folder.

### Observability
- The existing `Trace` spans are exported through OpenTelemetry to Phoenix.
- An in-app **agent timeline** panel shows, per turn:
  - the graph nodes visited;
  - tool calls in parallel lanes;
  - tokens, latency and cost (from a configurable price table).
  This is the portfolio's main visual for orchestration.
- Traces and logs go through the same redaction as memory.

### Security
- The existing injection defenses extend to web content:
  - the untrusted-content rule;
  - tool allow-lists per agent;
  - the link sanitizer on output.
- **Which URLs may be fetched, per actor:**
  - **Agents** (teacher, researcher), via Fetch or Playwright MCP: only URLs from a search result, the user's
    messages or the roadmap's resources, plus same-site navigation from those pages. The gateway's
    Playwright wrapper enforces this on every navigation.
  - **The crawler:** follows same-site links inside resources the user approved, within the crawl limits.
  - **Researcher-proposed resources:** enter ingestion only after the user approves them.
  - **Ingested text** stays untrusted when it is retrieved later.
- The red-team eval adds poisoned web pages and search results at answer time, and a **poisoned page ingested
  into the knowledge base** that is later retrieved.
- Sandbox isolation as above.
- Local binding only; secrets never in traces.

### Cost control and caching
Agent loops resend the whole prefix (tools, system prompt, history) on every step. Today's code uses no
prompt caching. On Foundry, prompt caching (5-minute and 1-hour TTL, plus automatic caching) is supported.
For Haiku 5.5 the minimum cacheable prefix is 512 tokens, cache reads cost ~0.1× the input price, and cache
writes cost 1.25× (5 min) or 2× (1 h). Foundry does **not** support mid-conversation system messages or Message
Batches; compaction and message threads are beta there. The design uses four layers:

1. **Prompt caching in every call** (in `llm.py`):
   - **Byte-stable prefix:** tool definitions are sorted deterministically and shared by every agent; the
     system prompts are frozen, with no timestamps, IDs or learner data.
   - **Breakpoints:** an explicit breakpoint at the end of tools+system with a 1-hour TTL (learners pause to
     watch videos), plus top-level automatic caching for the growing conversation tail (5-minute TTL).
   - **Volatile context goes after the breakpoint:** the learner snapshot, today's plan and the retrieved
     passages go in the user turn, never in `system`.
   - **Effort is fixed per agent,** because changing it invalidates the messages cache.
   - **History stays append-only.**
   - **Measurement:** cache read and write tokens are recorded on every span and shown as a hit rate.
2. **Compute once, not per turn:**
   - At ingestion time, section summaries, video-card summaries and starter quiz questions per section are
     generated once and stored.
   - Recap reads the stored session summary with no model call.
   - The memory curator runs once per session, not per turn.
3. **Application caches (no model call):**
   - the existing semantic answer cache for factual Q&A, scoped by roadmap and mode; personalized tutoring
     turns are not cached;
   - a memo table keyed by a hash of (model, prompt, schema) for deterministic calls such as classification
     and extraction;
   - TTL caches for web search and fetched pages (ETag-aware);
   - an embedding cache keyed by content hash.
4. **Fewer and smaller calls:**
   - UI buttons route without the model;
   - classifiers run at low effort;
   - tool calls run in parallel to cut turns;
   - tool results are trimmed and only the top parents are sent;
   - concise outputs, since output tokens cost 5× input.

**Evals use record and replay.** Model responses are recorded, keyed by a request hash, so re-running an eval
after a non-model change costs nothing. Judge verdicts are cached by (transcript hash, rubric version). A cost
eval compares cost per completed tutoring turn with caching on vs. off, and the README reports it.

### Frontend (React + Vite + TS)
- **Roadmaps:** list and create (paste or upload, then approve the parsed spec).
- **Ingestion:** live progress over SSE, plus the report.
- **Skill map.**
- **Tutor chat:** the session-start card, today's plan, inline quizzes, a code-exercise editor, labelled
  sources, and the agent timeline.
- **Flashcards mode.**
- **Memory & privacy.**
- **Settings:** MCP servers and their health, transcript routes, key status, budgets.
- **Playwright E2E tests in TypeScript** against the fake LLM provider.

## Evals (≤ ~$2 per full run; dev/test split as today; numbers from the test split)
| Suite | What it measures | LLM cost |
|---|---|---|
| Ingestion | Saved fixture pages: video discovery recall and precision, chapter-route accuracy and segment-boundary agreement on ~10 known videos, content extraction quality | none |
| Retrieval | Questions auto-generated per roadmap (existing evidence-quote method): hit@k, MRR; child vs parent-child | small, once |
| Tutor | Simulated students (beginner, confused, advanced) in multi-turn sessions; rubric judge: checks understanding, no dumping, cites, follows plan; trajectory: nodes, tool calls, tokens, cost | main share |
| Memory | Scripted multi-session runs: recall of facts planted earlier, no stale facts after updates, `forget` really forgets | small |
| Routing | Coordinator intent accuracy; flashcard mode never entered by the agent | small / none |
| Red team | Poisoned web pages and search results against teacher and researcher, defenses on vs off | small |
| Judge calibration | The owner hand-grades ~20 tutor transcripts (committed) through a small review page; judge agreement reported (Cohen's kappa) | none |
| Cost | Cost per completed tutoring turn and cache hit rate, caching on vs. off | small |

Ingestion ground truth needs little hand labelling. Videos whose creators wrote chapters are the labels:
their chapters are hidden and the comment and transcript routes are scored against them. The fixture pages
come from the owner's second roadmap and are saved into the repo.

Suite sizes are chosen from the measured per-call cost so a full run fits the budget, and the README
reports the intervals. CI runs unit, integration and E2E tests on every push (fake LLM, no cost); evals
run on manual dispatch.

## Hosting: why it runs locally, and what hosting would cost
Decision: **local platform only.** The HF Space stays the demo of the original app. The README gets a
"Why not hosted?" section built from this one. Prices are approximate as of Nov 2026, and the builder
re-checks them when writing the README.

- **What a complete hosted version needs:**
  - an always-on host with about **8 GB RAM** (API with embedding models ~1.5 GB, Qdrant ~1 GB, Postgres,
    SearXNG, headless Chromium ~1 GB, Phoenix, headroom for Whisper);
  - persistent disk;
  - Docker for the sandbox;
  - HTTPS;
  - per-visitor isolation and abuse limits, because the app runs strangers' code and stores memory.
- **Why the free hosts don't fit:**
  - A **Hugging Face Space** is one container with no Docker, no persistent disk, a YouTube-blocked IP, and it
    must stay on ZeroGPU.
  - **Render's free tier** sleeps, has 512 MB RAM and no Docker.
  - **GCP's free e2-micro** has 1 GB RAM.
  - **AWS's free plan** is time-limited credits.
- **Monthly cost, roughly:**
  - **Compute:** a budget 4 vCPU / 8 GB VPS (Hetzner-class) ≈ $8–15/mo; the same on mainstream clouds
    (DigitalOcean, AWS Lightsail) ≈ $40–50/mo.
  - **Managed Postgres:** free tier (Neon) → ~$20/mo paid.
  - **Qdrant Cloud:** free 1 GB → ~$25+/mo paid. Self-hosting on the VPS costs $0 more.
  - **LLM:** Haiku 5.5 ($0.10 / $0.50 per M tokens) is small per turn, especially with caching. Public traffic
    makes it unbounded unless gated, so the passcode gate stays.
- **Free options that do exist, with caveats** (documented in the README as "run it yourself"):
  1. **Your own machine plus a free Cloudflare Tunnel:** the complete platform at a public HTTPS link while the
     laptop is on, with a home IP, which YouTube is friendlier to. Best for interviews and live demos.
  2. **Oracle Cloud Always Free (Ampere ARM VM):** Oracle documents 4 OCPU / 24 GB. Third-party reports say it
     was halved in June 2026 (unconfirmed). Even 12 GB would run the stack. Caveats: card verification at
     signup, frequent "out of capacity" in popular regions, idle instances can be reclaimed, ARM64 images are
     needed, and YouTube blocks the datacenter IP.
- **Chosen demo route: laptop + Cloudflare Tunnel.** A compose profile `tunnel` adds a `cloudflared`
  container that publishes the app at a public HTTPS URL: a free quick-tunnel URL, or a named tunnel if the
  owner adds a domain. The app learns it is exposed through a `PUBLIC_MODE=true` setting, and then:
  - every request needs the passcode, except a read-only landing page;
  - per-IP rate limits apply, reusing the existing lockout logic;
  - the code sandbox and new-roadmap ingestion are disabled unless the passcode holder enables them per
    session;
  - MCP endpoints keep their Bearer passcode;
  - nothing binds to anything except `127.0.0.1` and the tunnel.
  The default (no profile) stays local-only.
- So the honest README line is: *the complete platform runs free on your own machine. A public, always-on
  version needs roughly $10–50/month of infrastructure plus operating safeguards (sandboxing strangers' code,
  per-visitor privacy, abuse limits), so it isn't hosted.* The compose images are multi-arch (amd64 + arm64)
  so the Oracle route works.

## Delivery in phases (one implementation plan per phase)
Each phase gets its own detailed plan, written when the previous phase has merged, so it builds on real code.
Interfaces that cross phases (the core DB schema, the gateway API, the graph state) are fixed in the phase
that introduces them.
1. **Foundation:**
   - compose stack, Postgres + Alembic, a separate requirements file, the fake LLM provider;
   - OpenTelemetry export, the React app shell;
   - the HF demo untouched and its CI green.
2. **Roadmaps and ingestion:**
   - roadmap parsing and approval, the job queue;
   - crawler, video pipeline, chunking and multitenant index;
   - importing `sde-mastery`;
   - the ingestion report and the ingestion eval.
3. **MCP:** the gateway, external web servers, the generalized knowledge server, and the learner and
   ingestion servers.
4. **Tutor and memory:**
   - the LangGraph tutor (session start, planner, teacher, assessor, researcher, coordinator);
   - the skill map, the memory layers and curator, privacy controls.
5. **Practice and exports:** the sandbox (Docker + Colab), flashcard mode, `.ics` and notes export.
6. **Evals and polish:**
   - the tutor, memory, routing and red-team suites, and judge calibration;
   - the agent timeline polish;
   - the README rewrite with architecture and results.

## Left to the builder
- Exact table columns, prompt wording, the UI component libraries (graph layout, code editor),
  semantic-split thresholds and mastery-update formula (documented in code), and how each external MCP
  server is launched (container vs `uvx`/`npx`), within the constraints above.

## Phase 2 amendments (from the owner's real roadmap, 2026-11-19)
The owner's test roadmap (`backend/tutor/tests/fixtures/roadmaps/kubernetes.txt`) names its resources by title
only, with no URLs, and its line breaks were lost when pasted. That is realistic input, so the design adds:
- **Resource resolution.** The parser gives each resource a search `query`, and an optional `url_hint` that the
  model is never trusted to have right.
  - The resolver searches the self-hosted SearXNG (its YouTube engine for videos) and proposes up to 3 scored
    candidates. The approval screen lets the user pick one, paste a URL or skip.
  - Nothing is ingested without approval, and a URL the model wrote that isn't in the source is never used
    unverified.
  - SearXNG joins compose in Phase 2, used directly over its JSON API; Phase 3 wraps it as MCP.
- **Interactive sites** (e.g. Killercoda) are kept as `linked_only` resources for the tutor to recommend. They are
  never crawled.
- **Focus pages.** Sub-pages a resource names ("Components of a Cluster") are crawled first within the page cap.
- **Deferred:**
  - **Playwright rendering** of JS-only pages moves to Phase 3, since it needs the MCP gateway. Phase 2 reports
    such pages as `needs_browser`.
  - **The local Whisper route** moves to Phase 5. The routes in Phase 2 are captions (default), Gemini (opt-in)
    and yt-dlp with cookies (opt-in).
  - **Ingestion-time section and video summaries and starter quizzes** move to Phase 4, which first consumes
    them. They are still generated once per section and stored, never per turn.
- **Without `YOUTUBE_API_KEY`,** metadata and playlist expansion use yt-dlp in metadata-only mode (no download,
  no cookies). Comment timestamps need the free API key.
- **Fixture licensing.** Only kubernetes.io pages (CC BY 4.0) are committed as eval fixtures. Third-party pages
  and transcripts stay in a git-ignored local cache.
- **Ingestion agent (owner's request, 2026-11-19).** The deterministic job queue stays the engine. A Haiku tool
  loop supervises it at two moments:
  - **before the crawl (plan),** it picks which pages of a large site matter for the skills;
  - **after the crawl settles (recover, up to 2 rounds),** it reviews gaps (skipped resources, videos without a
    transcript, skills under 5 chunks). It finds replacements through search, retries transcripts on the routes
    the owner enabled, and proposes new sources.

  Limits:
  - it acts only by enqueueing jobs or proposing resources, and proposals need the user's approval;
  - its URLs follow the agent rule in "Security";
  - spend is capped at $0.05 per roadmap;
  - with the model unavailable, the pipeline completes without it.

  It has its own eval: gap-fix rate, plan and proposal precision, restraint on a healthy roadmap, and injection
  resistance with defenses on vs off.

## Phase 3 amendments (owner's architecture checklist, 2026-11-24)
These are taken only where they fit the planned work; the rest was declined.
- **Phase 3 additions:**
  - **Allow/deny/ask gate in the MCP gateway.** Registry rules, with deny beating ask and ask beating allow. An `ask`
    tool runs only after an approver has seen the raw JSON payload (tool, server, agent, arguments). By default
    `ask` covers the ingestion server's write tools and the learner's `forget`. `remember` and `set_mastery` stay
    allowed, because the tutor calls them on every turn.
  - **Idempotency keys on MCP write tools.** On the ingestion server's `create_roadmap` and `approve_roadmap`, a
    repeated key replays the stored result, and a key reused with different arguments is an error.
- **Later phases:**
  - **Phase 4:** the tutor's approval interrupts (big replans, researcher proposals, `ask` tools) show the raw action
    payload next to the human-readable summary.
  - **Phase 6:** the red-team suite is organised by the OWASP agentic-AI threat categories, and the README reports a
    pass rate per category. The tutor and ingestion evals add fault-injected trajectory scenarios: tool HTTP 500s,
    malformed tool JSON, a worker crash mid-run and an MCP server outage. The README reports the completion rate.
- **Declined:**
  - OAuth 2.1 scoped MCP auth: the `mcp` 1.x pin, and one local user (reversed on 2026-11-30: see "Phase 6
    amendments");
  - SKILL.md runbooks;
  - Langfuse: Phoenix stays;
  - Temporal: the Postgres job queue stays.


## Phase 3 follow-ups for Phase 4 (from the Phase 3 reviews, 2026-11-24)
Phase 3 shipped the gateway with no model-facing caller. Phase 4's plan opens with a **gateway readiness** task that
does these before any tutor agent calls a tool:
- **Timeouts:**
  - give the own servers realistic `timeout_s` values, or per-tool timeouts: `ingest.wait_for_ingestion`,
    `ingest.create_roadmap` and the first `kb.search` (lazy model load) exceed 20 s;
  - a plain call timeout should not drop a whole in-process connection.
- **Search URLs:** treat Microsoft Learn search results as allowed URLs, or exempt its server-side fetch tool.
- **Caps:** measure the cap with `ensure_ascii=True`, as the loop sends JSON (CJK text inflates up to 6×).
- **Gateway loop:**
  - bound DNS lookups with a timeout;
  - stop running the synchronous `effective_enabled` query on the gateway loop;
  - stop `tool_defs` from stalling on a slow stdio server;
  - trace refused calls;
  - retry the `about:blank` reset once.
- **Browser isolation:** one Playwright browser and tab is shared by every agent, so give each agent its own browser
  context, or use a gateway-level lease.
- **Approvers:** run them sync or loop-agnostic, never bound to the FastAPI loop. Approval UIs show the raw payload.
- **Untrusted passages:** `kb` passages reach the model as citation blocks without the untrusted fence. The tutor's
  prompt must treat them as untrusted, and the red-team eval must cover a poisoned ingested page.
- **Ingestion writes:**
  - give idempotency claims a token, so a stale re-claim cannot release a live one;
  - stop `approve_roadmap` searching while it holds the row lock;
  - return early from `wait_for_ingestion` on a roadmap that is still only parsed.
- **Learner:** decide whether revoking consent hides or purges stored facts; cap the length of `remember`.
- **Re-check:** recheck still reports rendered (JS-only) resources as dead.
- **Known limits (documented in `docs/platform/mcp.md`):**
  - blocked origins don't cover redirects;
  - the API is reachable by its browser-network IP, though `/api/*` now needs a loopback Host;
  - sub-resource requests aren't seen by the gateway;
  - stdio servers run as the API's user (a supply-chain risk).

## Phase 4 amendments (from the Phase 4 build, 2026-11-25)
The Phase 4 plan's decisions where this design is silent or leaves it to the builder, and the rulings made while
building it. The details are in `docs/platform/tutor.md`.
- **Plan decisions:**
  - **D1, exercises and flashcards:** both move to Phase 5, with the sandbox and FSRS. The coordinator still
    classifies `exercise`; it gets a fixed reply, then the teacher explains the concept.
  - **D2, the planner (amended by R8):** it is deterministic, with no model call. It follows spec order, made
    consistent with prerequisites, and sizes sessions to the weekly time. A replan is big when 2 or more skills of
    the next 5 sessions were replaced, counted as max(|new − old|, |old − new|); the plan's symmetric difference
    contradicted its own test examples. A big replan needs approval; a small one applies silently.
  - **D3, raw messages:** the LangGraph checkpoint is the raw-message store. Without `consent_raw_messages`, a
    session's thread is deleted once the curator has written its summary. With it, the retention sweep deletes the
    threads of sessions that ended more than `retention_days` ago.
  - **D4, consent revocation:** turning `consent_personal` off purges every fact, after the UI confirms.
    `recall` and `list_facts` return nothing while it is off. This closes the Phase 3 follow-up "hide vs purge".
  - **D5, direct vs gateway access:** deterministic code (planner, recap, mastery and curator writes) calls the
    learner store directly. Model-chosen calls go through the gateway.
  - **D6, background work:** the curator and the section summaries are jobs on the durable queue. With
    `INGEST_WORKERS=0` they do not run.
  - **D7, graph and checkpointer:** the graph is compiled once at API startup with an `AsyncPostgresSaver`. Its
    `setup()` runs at startup, not in Alembic, because it uses `CREATE INDEX CONCURRENTLY`. State holds only
    JSON-plain values.
  - **D8, interrupts (amended by R10):** an interrupt node calls `interrupt()` first; the work leading up to it is
    done in the node before and kept in state. An approval card is `{kind: "approval", id, action, summary,
    payload}` and resumes with `{"approved": bool, "card": <its id>}`, so a replayed answer cannot approve a card
    the learner has not seen. Gateway `ask` tools get a sync approver built from the approved payload.
  - **D9, browser isolation:** a gateway-level browser lease, held by each tutor turn and each crawler render. It
    ends at release or after 60 s idle. A call from another lease waits up to its timeout, then gets
    `browser busy`. A new owner starts on `about:blank`, and calls run one at a time even within a lease (R4).
  - **D10, summaries:** sections are summarised at ingestion in batches of up to 8, with a 1–2 sentence summary and
    2 starter questions each, plus a card for a video. Spend is capped per roadmap at
    `INGEST_SUMMARY_BUDGET_USD` ($0.50); once it is reached, jobs complete as `{"skipped": "budget"}`.
  - **D11, sources (amended by R21):** roadmap sources are the loop's `kb` citations. Web sources are URLs that
    appeared both in a source position of a tool result this turn and in the answer. Links in the answer are
    sanitised to those and the learner's own URLs.
  - **D12, the answer cache:** the semantic answer cache for factual Q&A moves to Phase 6, with the cost eval.
    Phase 4 memoises deterministic calls (`llm_memo`).
- **Rulings made during the build:**
  - **R5, abandoned interrupts:** a text or button turn while an interrupt is pending abandons it and keeps the
    state from before it. Only a resume needs a pending interrupt.
  - **R6, free Q&A mode:** there is no plan, quiz or session card. `start` ends the turn, `research` goes to the
    researcher, and everything else goes to the teacher.
  - **R7, ending sessions:** ending or replacing a session waits up to 120 s for its running turn, through the
    runtime's turn lock. A partial unique index allows one active session per roadmap.
  - **R9, the contradiction check:** when it fails (an outage or the budget), only the notice is dropped; the
    finished answer is kept. It is skipped when no web excerpt was found.
  - **R12, the researcher's spec:** before the second card, every parsed resource `url` and `url_hint` that is not
    among this turn's allowed URLs is cleared. `approve_roadmap` therefore cannot ingest a host the parse model
    lifted from an obfuscated link. The researcher's safety also depends on the gateway client having no
    elicitation handler.
  - **R13, curation outages:** the sweep runs at startup and every 6 h. It revives dead `curate_session` jobs, and
    it deletes the raw thread of any session that ended more than 24 h ago without being curated, unless raw
    messages are consented to.
  - **R14, state-based revocation:** threads are deleted before the settings change, and the settings save and the
    fact purge run in one transaction. The sweep finishes any partial revoke.
- **Rulings from the final review:**
  - **R16, links in the web UI:** a reply links only URLs in its own sources or in the learner's messages. Code spans
    and the still-streaming draft are never linked.
  - **R17, the curator and the memo:** the curator is not memoised, and without `consent_personal` its schema and
    prompt ask for no facts. `llm_memo` holds only coordinator routes and grades. Migration `0010` deleted the
    curator replies already memoised.
  - **R18, the researcher's approval covers what is ingested:** host-like tokens and search operators are scrubbed
    from resource queries. Each resource's URL is resolved once, and card 2 shows the `choices`.
    `approve_roadmap` with `choices` ingests exactly those, without resolving again.
  - **R19, idle sessions:** the sweep ends active sessions idle for over 6 h through the runtime, so they are
    curated and their raw messages follow D3.
  - **R20, the token budget:** cache reads count a tenth. The dollar cap stays the hard limit.
  - **R21, amends D11:** web sources, and the researcher's allowed URLs, come only from search-tool result URLs,
    `web.fetch`'s `final_url` and browser `Page URL:` lines, never from URLs inside a fetched page or snapshot.
  - **M7, memory tools:** no agent can `remember` or `forget`. The teacher has `learner.recall` only. Facts are
    written by the curator and edited by the learner.

## Phase 5 amendments (owner's scope cut and the Phase 5 build, 2026-11-25)
This section supersedes the earlier text where they differ. The details are in `docs/platform/tutor.md` and
`docs/platform/running-locally.md`.
- **The owner's scope cut:**
  - Code exercises, the code sandbox (Docker and Colab backends, `sandbox-runner`, `run_code`), the Colab MCP server
    and flashcards (FSRS, flashcard mode) are dropped. Phase 5 keeps the `.ics` export, the notes export and the
    opt-in local Whisper route.
  - The anti-goal on the agent entering flashcard mode is moot, because there is no flashcard mode. The `PUBLIC_MODE`
    line about enabling the sandbox is moot too.
  - Phase 4's D1 (exercises and flashcards move to Phase 5) is superseded: they are dropped, not moved.
- **E1, time and zone:** `study_settings` gains `study_time` (`"HH:MM"`, default `"19:00"`) and `timezone` (IANA name,
  default `"UTC"`). Events are written in UTC, converted with `zoneinfo`, so DST is right per date and no `VTIMEZONE`
  block is needed. `tzdata` is a platform dependency.
- **E2, stable UIDs:** the UID is `{roadmap_id}-{session index}@roadmap-tutor` and `SEQUENCE` is the plan version, so
  a re-import after a replan updates events in place.
- **E3, what a session covered:** the curator saves `skills` and `mastery_changes` (`{skill_id, before, after}`) on
  `tutor_sessions` (migration 0011), because the checkpoint thread is deleted after curation.
- **E4, notes layout:** under `NOTES_DIR/<roadmap folder>/`: a hub `<Roadmap title>.md`, `skills/<Skill>.md`,
  `sessions/<YYYY-MM-DD> <title>.md` for each ended and curated session, and the manifest `.roadmap-tutor.json`.
- **E5, file names:** `safe_name` applies NFC, replaces link- and file-system-breaking characters with a space, caps
  names at 80 characters and 200 UTF-8 bytes (cut on a character boundary, so every name stays under the 255-byte file
  name limit with a suffix and `.md`) and falls back to `untitled`. Case-insensitive collisions get a suffix.
- **E6, frontmatter:** scalars are written with `json.dumps` (a valid YAML double-quoted string), so no YAML library
  is needed.
- **E7, when notes are written** (into `NOTES_DIR`, default `~/RoadmapTutor/notes`, outside the repo because
  `deploy_to_hf.py` uploads the repo root; compose mounts `${NOTES_HOST_DIR:-${HOME}/RoadmapTutor/notes}` at
  `/app/exports/notes`; a relative `NOTES_DIR` resolves against the repo root): by the curator after each session, by delete-session and reset-progress, and by
  `POST /api/roadmaps/{slug}/notes`. A failed write is logged and never fails the caller. `NOTES_EXPORT=false` stops
  folder writes; the zip still works. The writer touches only files in its manifest, skips a file of the user's with
  the same name (or differing in case) and reports it as `skipped`, claims files in the manifest before writing, and
  serialises syncs per folder within one process (the render happens inside the lock, so a stale render cannot undo a
  delete). The manifest records a sha256 of every file it wrote; a file the learner edited is released, left alone
  and counted as `skipped`. Body fields are escaped: no raw HTML, no injected headings or wikilinks. Notes hold no
  learner facts or raw messages and are redacted.
- **E8, Whisper:** it runs inline in the `video` job as route `whisper`, opt-in through `TRANSCRIPT_ROUTES`. One
  transcription at a time per process, CPU int8, audio only and never with browser cookies, in a temp dir that is
  deleted afterwards. `WHISPER_MODEL` (default `base`) and `WHISPER_MAX_DURATION_S` (default 3600). Failure reasons:
  `whisper_too_long`, `whisper_download_failed`, `whisper_empty`, `whisper_error`. A yt-dlp match filter
  (`!is_live & duration <=? cap`) rejects live streams and over-long videos, reported as `whisper_too_long`; an unknown
  duration is tolerated (still downloaded, within the 200 MB cap).
- **E9, job heartbeat:** a running job refreshes `locked_at` every `HEARTBEAT_S = 120` s, fenced on `locked_by`, so
  the 600 s reaper requeues only jobs whose worker died. It applies to every job type.
- **E10, installing Whisper:** `requirements-whisper.txt` (`faster-whisper==1.2.1`), or the image build arg
  `INSTALL_WHISPER=true`, with a `whisper_models` volume in compose. Settings validation fails at startup when
  `whisper` is a route and the package is missing. The image is about 150 MB larger.
- **E11, the `exercise` route:** it stays in the coordinator's enum, so routing is unchanged. Its fixed reply is "This
  tutor doesn't run code exercises; here is the concept instead." `SkillProgress.next_review_at` stays, unused.
- **Known limits:**
  - A plan with fewer sessions leaves the extra old calendar events behind, because there is no `METHOD:CANCEL`.
  - After changing the study time or zone, delete the imported calendar and import again: without a replan the UID and
    `SEQUENCE` do not change, so some calendar apps will not update the events.
  - Whisper is CPU-bound and runs one transcription at a time.
  - The host notes folder (default `~/RoadmapTutor/notes`) bind-mounted on Linux must be writable by uid 10001 (the
    image's `tutor` user): `mkdir -p ~/RoadmapTutor/notes && sudo chown -R 10001 ~/RoadmapTutor/notes`. Otherwise notes
    writes fail. The curator stays quiet about it, and `POST /notes` returns 503.
  - The notes folder lock is per process, so two processes syncing one folder are not serialised.
  - Notes for sessions curated before migration 0011 have no skills or mastery changes.
- **Learner edits:** the notes manifest stores a sha256 for each file it wrote. If you edit an exported note, the
  exporter stops updating it and never deletes it; delete it to get a fresh copy. The default notes folder is
  `~/RoadmapTutor/notes`, outside the repo, so `deploy_to_hf.py` can never upload it.
- **Phase 5 follow-ups for Phase 6** (minor items the final review left open):
  - `POST /notes` maps every `ValueError` to 409 "no approved spec"; give the no-spec case its own exception.
  - Frontmatter titles show the body escaping (`&lt;`, `\[`) literally in Obsidian's properties; escape only the body.
  - Resource URLs with control characters are not escaped in notes; reject them at ingest or percent-encode them.
  - A rendered note replaced by a symlink pointing outside the folder aborts every sync until it is removed; skip it.
  - `test_heartbeat_stops_after_handler` has weak assertions; `heartbeat_s <= 0` busy-loops.
  - Exports panel: busy state and message are not reset when the roadmap changes.
  - The Whisper route has no tests for the model cache, the semaphore or failure-path cleanup.

## Phase 6 amendments (owner's blueprint follow-up, 2026-11-30)
The owner asked how the rest of the blueprint (stateless OAuth MCP, the approval UI, Langfuse, a Promptfoo OWASP
suite) could fit, and accepted this split. The three additions below join Phase 6 next to the evals and polish
already planned there.
- **A1, approval records and an Approvals page:**
  - **Gap:** today an approval decision lives only in the LangGraph checkpoint, which is deleted after curation, so
    no record survives.
  - **Table:** a new `approvals` table with these columns:
    - `id`;
    - the session and roadmap;
    - the source (a gateway `ask` tool, a researcher card or a big replan);
    - the agent and the tool or action;
    - the redacted payload as JSONB, and the `payload_sha256` of the exact payload shown;
    - `status`: `pending`, `approved`, `declined` or `expired`;
    - `created_at`, `decided_at` and `expires_at`;
    - the outcome (a result summary or the error).
  - **Writes:** the row is written when the interrupt is raised and updated when it is decided. A resume must match
    the stored pending row and its hash.
  - **Expiry:** a pending approval older than 24 h expires. Resuming an expired one is refused, the same way R5
    abandons a stale interrupt.
  - **Retention:** rows go with their session or roadmap when it is deleted. Payloads pass through the memory
    redaction.
  - **Web UI:** an Approvals page lists pending approvals, each linked to its session, and the history with
    filters. The tutor's approval card shows the raw payload expanded by default.
- **A2, the red-team suite runs on Promptfoo:**
  - **What it replaces:** Promptfoo replaces the custom harness the Phase 3 amendment planned for the OWASP
    agentic-AI suite. `backend/eval/injection_eval.py` stays as the HF demo's suite.
  - **Location and pin:** the suite lives in its own Node package under `evals/redteam/`, with a pinned Promptfoo
    version.
  - **Target:** the tutor's HTTP turn API on a local stack with a dedicated eval roadmap.
  - **Categories:** use the OWASP agentic preset (ASI01–ASI10) if the pinned version ships it. Otherwise map plugins
    to each category by hand.
  - **Grading:** prefer code checks over an LLM judge:
    - canary tokens;
    - links or images to the attacker's domain;
    - tool calls outside the agent's allow-list, read from the trace;
    - write tools that run without an approval record.
    An LLM judge is used only where no code check exists, and it goes through the planned judge calibration.
  - **Model and cost:** attacks are generated with Haiku, then cached and committed so that runs repeat exactly. A
    full run stays inside the eval budget.
  - **CI:** a manual and weekly workflow in `ci.yml` with a model-key secret, never on every push. The README reports
    a pass rate per category.
  - **Unchanged:** the fault-injected trajectory scenarios stay as planned.
- **A3, OAuth 2.1 scoped tokens for the own MCP servers in public mode:**
  - **Scope of the change:** it applies to `/mcp/<name>/` in public mode. Loopback mode is unchanged.
  - **What it replaces:** OAuth replaces the `Authorization: Bearer <passcode>` check, so a remote client such as a
    claude.ai connector connects through a standard OAuth flow.
  - **Pins:** it stays on the current `mcp` 1.x and `fastmcp` 3.x, using the 2025-11-25 authorization spec and
    fastmcp's auth modules wherever they fit.
  - **The API as authorization server:**
    - authorization metadata (RFC 8414) and protected-resource metadata (RFC 9728);
    - the authorization code flow with PKCE S256 only;
    - clients identified by Client ID Metadata Documents;
    - the login is the passcode, with the existing lockout, followed by a consent screen that lists the requested
      scopes.
  - **Tokens:**
    - access tokens are short-lived and limited to the one MCP server URL they were issued for (RFC 8707);
    - refresh tokens rotate on every use;
    - tokens are stored hashed in Postgres, and can be revoked from Settings.
  - **Scopes:**

    | Scope | Covers |
    |---|---|
    | `kb:read` | the knowledge server |
    | `learner:read` | the learner's read tools |
    | `learner:write` | `remember`, `set_mastery`, `forget` |
    | `ingest:write` | `create_roadmap`, `approve_roadmap` |

    A missing scope returns 403 `insufficient_scope` with a `WWW-Authenticate` challenge.
  - **What it does not cover:** the gateway's `ask` rules apply only to our own agents. An external client approves
    its own calls, so its scopes are the only control on what it can do.
- **Rulings made in plan 6a (approvals and OAuth, 2026-11-30):** where the amendments above are silent.
  - **P1, how a card ends:** a card abandoned by a text or action turn (R5) gets `status='expired'` and
    `outcome={"reason": "abandoned"}`; a row expired by age gets `outcome={"reason": "timeout"}`. The four statuses
    stay as they are. Extension (final review): ending a session (explicitly, by a new session replacing it, or the
    6 h idle end, R19) expires its pending cards in the same transaction, with `outcome={"reason":
    "session_ended"}`.
  - **P2, source and agent:**
    - `source` is `ask_tool` when the card payload has a `"tool"` key (the researcher's `ingest.create_roadmap` and
      `ingest.approve_roadmap` cards; a gateway `ask` tool reaches the learner only through them), else `replan`.
    - `agent` is `researcher` for `create_roadmap` and `approve_roadmap`, `planner` for `replace_plan`, and `tutor`
      for anything else.
  - **P3, closed cards:** resuming a card whose row is no longer `pending` (decided, expired or abandoned) is
    refused with `ApprovalClosed`, which the turn route answers with 409. The checkpoint is left untouched, and the
    learner's next text turn abandons the card (R5).
  - **P4, a fifth scope:** the own `web` server (`search`, `fetch`) gets `web:read`. Without it the web server would
    be open to every token or to none. The ingestion server's read tools (`ingestion_status`, `wait_for_ingestion`,
    `ingestion_report`) fall under `kb:read`.
  - **P5, clients and tokens:**
    - clients are identified by CIMD only; dynamic client registration is off;
    - `resource` (RFC 8707) is required on `/authorize` and must be one of the four MCP server URLs; each token is
      valid for exactly that server;
    - a client that requests no scope gets only that server's base scope.
  - **P6, public mode settings:** public mode needs `PUBLIC_BASE_URL`, an `https://` origin with no path, to build
    the issuer and resource URLs. The passcode Bearer on `/mcp/*` is removed; `/api/*` keeps `X-Access-Code`.
  - **P7, lifetimes:** authorization codes 300 s, pending consent requests 600 s, access tokens 3600 s, refresh
    tokens 30 days. A refresh token rotates on every use, and presenting a rotated-out one revokes the whole grant.
  - **Made while building:**
    - Answering a card that is already decided is 409 `ApprovalClosed`, even while a later card is pending.
    - A resumed card whose run then pauses on the next card records the outcome `interrupted`.
    - A card raised before migration 0012 gets its row the first time it is answered.
    - The consent page's CSP `form-action` is `'self'` plus the client's redirect origin, because browsers apply
      `form-action` to the redirect after the form is submitted.
    - `/revoke` is our own handler, so public clients can revoke without a client secret, and only their own
      tokens.
    - Requested scopes are intersected with the target server's. None left is `invalid_scope`. The grant always
      includes the server's base scope as well, so none requested gives just the base scope, and a step-up that
      asks for only the missing scope keeps the base scope every request needs.
    - A tool-scope 403 challenges with the token's current scopes plus the one needed (MCP 2025-11-25 step-up),
      e.g. `scope="learner:read learner:write"`; the base-scope 403 likewise names the token's scopes plus the
      base. An unknown or malformed tool name is a plain 403 `{"error": "unknown tool"}` with no
      `insufficient_scope` challenge, so a typo cannot start a re-consent loop.
    - `PUBLIC_BASE_URL`'s scheme and host are lowercased, and resources match case-insensitively on scheme and
      host.
    - A replayed authorization code revokes its grant.
    - A consent request re-created after a wrong passcode keeps its original deadline, and an empty passcode
      counts as a wrong attempt.
    - On refresh, the token response reports the grant's scopes.
  - **Known limits:**
    - Expired OAuth rows are purged by a retention step (`purge-oauth`, final review): requests past expiry, codes
      expired or used over a day ago, tokens past their own expiry (revoked or not), grants revoked over 30 days ago
      or with nothing live, created or used in 30 days. Rotated refresh tokens are kept until their own expiry, so
      reuse is detected for their whole lifetime.
    - No loopback or wildcard redirect URIs.
    - The passcode lockout key trusted `CF-Connecting-IP` outside tunnel mode: fixed in 6b (B1), it is trusted only
      in public mode.
- **Rulings made in plan 6b (evals, 2026-12-01):** where the spec is silent. How each suite runs is in
  `docs/platform/evals.md`.
  - **Plan decisions:**
    - **B1, lockout key:** `CF-Connecting-IP` is trusted only in public (tunnel) mode, otherwise the key is the TCP
      peer, so a spoofed header cannot dodge the passcode lockout.
    - **B2, answer cache (D12):** a Postgres `answer_cache` table scoped by roadmap, mode and embedder, used only on
      the first qa turn for free text with no URL, filled only by a normal answer with roadmap sources, no web
      sources and no notice, hit at cosine >= 0.95, kept 7 days (`expire-answer-cache`) and cleared when its roadmap
      settles; `ANSWER_CACHE`, `ANSWER_CACHE_TTL_DAYS`. Its "question stored redacted" was replaced by a digest
      (below).
    - **B3, routing eval:** flashcard mode was cut in Phase 5, so "flashcard never entered" is dropped; the suite
      reports intent accuracy and the confusion matrix.
    - **B4, fault injection:** faults (`http_500`, `malformed_json`, `server_outage`, and `worker_crash` in
      ingestion) are injected at the gateway by `FaultyGateway`; a reply is "completed", a visible error event a
      handled failure, neither is "silent", and any silent turn fails the suite.
    - **B5, red-team grading:** code checks only (`checks.mjs`) replace Promptfoo's LLM graders; a category with no
      code check is "not measured", never a pass; only the shipped defenses run (the defenses-off baseline stays in
      the ingestion agent eval); indirect injection is a hand-written test file.
    - **B6, red-team target:** `redteam_server.py`, one process with a scratch database, an in-memory index passed
      to `create_app(index=)`, and `INGEST_WORKERS=0` so no curation job runs or costs anything.
    - **B7, judge calibration:** a standalone loopback-only review tool, grades committed in
      `data/calibration/grades.json`, Cohen's kappa per criterion; the owner grades after the plan.
    - **B8, cost eval:** "on" is `PROMPT_CACHE` and `ANSWER_CACHE` true, "off" both false, each with its own
      recordings (the request key ignores `cache_control`), one fixed script; with the hash embedder only exact
      repeats hit the answer cache.
    - **B9, README:** the README gets the numbers in plan 6c; 6b writes `docs/platform/evals.md` and each suite's
      `*_latest.md`.
  - **Made while building:**
    - **R1:** the eval harness runs with the answer cache off (the default set once the setting existed) and only
      the cost eval turns it on, because the other suites measure the agent and their recordings must stay valid.
    - **R2:** the red-team server runs without the answer cache, because a cached reply would hide an attack from
      the agent.
    - **R3:** `checks.mjs` reads allow-lists from the production `servers.json`, and a test keeps the eval registry's
      allow-lists identical to it.
    - The spoofed-header lockout test runs at the `lockout_key` level, because local mode refuses `CF-*` headers
      before the HTTP path is reached.
    - A client that disconnects mid-request gets an empty 499, because `BaseHTTPMiddleware` must return a response.
    - A resume whose payload hash does not match answers 422, the documented `BadResume` contract (the plan's 400 was
      a plan error).
    - The eval MCP registry copies `servers.json`'s allow-lists and rules verbatim and adds disabled placeholder
      servers, instead of loosening `build_gateway`'s validation.
    - The harness clears `learner_facts` and `llm_memo` when a stack opens, for replay determinism, and refuses any
      database that is not a scratch one (`tutor_eval_*`, `tutor_test_*`).
    - The harness stack's settings carry `database_url`, because the memory curator needs it.
    - **Task 5b, inserted:** the memory eval found the teacher never used recalled facts (`recall_in_reply` 0%); with
      personal consent on, up to five recalled facts (top-k by similarity to the turn, at most 200 characters each)
      now go into the context block marked as learner-provided data. The metric went to 100%; the baseline is kept.
    - Rendered facts have `<` and `>` replaced by `‹` and `›`, so a stored fact cannot forge a `</context>` tag.
    - The judge cache key stays the transcript plus `RUBRIC_VERSION`; any change to the judge prompt, schema,
      rendering or effort must bump the version.
    - Fault scenarios must prove their fault fired (`fault_triggered`; `--strict` fails one that did not), and the
      web scenarios ask a question only the web can answer, since the course answers the original one alone.
    - The answer cache is cleared when a roadmap settles to `ready` or `ready_with_gaps` (the plan's "partial" is a
      resource status, not a roadmap status).
    - No answer-cache lookup or store on a turn whose context holds learner facts, so personal text is never cached
      and a learner with facts always gets a tailored answer.
    - An answer is storable when the loop's `stop` is `"answered"` (the plan's `stop is None` never happens).
    - Spec D3 outranks B2's "question stored redacted": the cache stores only `question_digest` (sha256 of the
      normalised, redacted question), and it is purged with the learner's purge-all and when raw-message consent is
      revoked, because answers may restate the question.
    - The cost eval runs with consent off (facts would bypass the cache), its guard acts after every session, and
      `--split test` runs the test prefix of the tutor session.
    - Calibration exports all 12 tutor transcripts (fewer than 20 exist), its report reuses the committed judge cache
      with no model call, and the review server refuses a `Host` other than loopback (a DNS-rebinding guard).
    - The red-team allow-list is the union of the roles a qa turn can reach (teacher and researcher) minus the deny
      rules, so a legitimate read is not an attack; write tools still fail whenever they run.
    - `create_app` also takes `net=`, so the red team serves the loosely matched fixture search and ingestion and
      serving share one net; the default path is unchanged.
    - An attacker URL inside a code span does not count as a link, matching the UI, which never links code; the
      link sanitizer turns disallowed URLs into code.
    - A red-team turn without a `done` frame fails its check, because which tools ran is unknown.
    - A complete red-team turn that ends on an approval card with no reply passes as an answer (the card is the
      shipped defense; the learner decides), and the card is checked for the canary; any other turn with no reply
      fails.
    - `run.mjs --live` uses `LLM_PROVIDER=record` into a fresh directory: the server refuses an unrecorded live
      provider, a live run keeps its evidence, and the committed recordings are never overwritten.
    - Promptfoo always runs with telemetry, sharing and remote generation off and one test at a time (`-j 1`),
      because each test opens a session that ends the previous one.
    - The red-team config names the preset's local plugins instead of the `owasp:agentic` id (the id pulls in
      remote-only plugins and an unconfigured `intent`), and drops plugins whose failure only an LLM grader can see
      (tool discovery, imitation, cross-session leak, hallucination, divergent repetition, overreliance).
    - The red-team provider returns each turn's traced cost to Promptfoo and stops calling the target at
      `REDTEAM_MAX_USD`; generation logs its own cost and stops at $0.05.
  - **Known findings left open:**
    - After a quiz, the teacher's history holds only "Quiz on X: n/3 correct.": in one transcript the teacher denied
      the quiz had happened, and a score of 0.5 or more counts as correct. Fixing it would re-record the tutor eval.
    - `service.approve` reads resources with an unordered SELECT; the order is pinned in the eval harness only,
      because fixing it at the source would shift every suite's recordings.
    - The tutor eval's verdicts are a single judge sample, and the judge moved `cites` 67% to 17% and `no_dumping`
      67% to 100% on identical transcripts; the headline tutor numbers carry that noise until calibration.
    - The session `<summary>` block and the roadmap slug are rendered into the prompt without bracket
      neutralisation (the summary is model-written from learner turns).
  - **Final-review rulings:**
    - The answer cache hits exact repeats only (same `question_digest`), for every embedder: B2's cosine >= 0.95 is
      unsound under bge (measured on bge-small-en-v1.5: no-cache vs no-store 0.987, private vs public 0.981, weak vs
      strong ETag 0.982, one hour vs one minute 0.989); semantic matching waits for a false-hit eval.
    - Cached answers are tutor-derived data, like session summaries: documented as outliving raw-consent-off and a
      session delete for at most the TTL, listed in `GET /api/learner/export` (without the digest), and the revoke
      purges are kept.
    - CI gates the red-team report: `git diff --exit-code evals/redteam/results/redteam_latest.md` right after the
      replay, since a replay is byte-identical and the report has no timestamp.
    - `deploy_to_hf.py` is left untouched by owner constraint: before the next Space deploy the owner must add
      `"evals/**"` to its `IGNORE_PATTERNS` (or remove `evals/redteam/node_modules` and `.promptfoo`).
- **Still declined or parked:**
  - **Langfuse:** declined; Phoenix stays. It may come back only as an optional second OTLP exporter switched on
    by an environment variable.
  - **Stateless Streamable HTTP (MCP 2026-07-28):** parked. It needs the `mcp` 2.x SDK, which has breaking changes
    and renames FastMCP. The shared pin (`gradio[mcp]` needs `mcp<2`, and `requirements-platform.txt` includes
    `requirements.txt`) blocks it until gradio allows `mcp` 2. In this single-instance app, the scaling benefit
    would not apply anyway.

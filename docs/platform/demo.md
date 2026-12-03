# Running a live demo

The platform can't be hosted for free (see [Why not hosted?](running-locally.md#why-not-hosted)), so a recruiter who
wants to try it gets a short, capped session on your own machine. A visitor asks for a demo on the portfolio, your
phone gets a Telegram message, you run `./demo up`, and the visitor is sent into a separate copy of the app that is
seeded with the Kubernetes roadmap and signed in for them. When the time or the budget runs out, everything is torn
down and the demo stack's data is deleted.

The design is in [the spec](../superpowers/specs/2026-12-03-live-demo-on-request-design.md). This page is how to
set it up and run it.

## The flow

```
 portfolio card "Try the live demo"
        |
        v
 waiting page  (arubad.github.io/demo/roadmap-tutor/)
        |  POST /request, then polls GET /status
        v
 Cloudflare Worker  ----------------------->  Telegram: "run ./demo up"  (one message, edited as things happen)
        ^                                                |
        |                                                v
        |                                   you run ./demo up on the laptop
        |                                     demo stack on :8100  ->  Tailscale Funnel
        |  POST /live  (signed: URL + one-time ticket)   |
        +------------------------------------------------+
        |
        v  the page's next poll gets the URL
 visitor is redirected to  https://<machine>.<tailnet>.ts.net/#demo=<ticket>
   (or sees a "live demo is ready" banner if the video is playing)
        |
        v  the app trades the ticket for a pass, then the visitor uses the tutor
 pass ends: 45 min after sign-in, budget used up, or you press Ctrl+C
        |
        v  ./demo posts /offline, turns the Funnel off, removes the stack and its volumes, writes the ledger
 the Worker is idle again; the waiting page shows the demo is over
```

Pieces and where they live:

| Piece | Where |
|---|---|
| Portfolio card and waiting page | the portfolio repo, `demo/roadmap-tutor/index.html` |
| Worker (one Durable Object, Telegram) | `demo-worker/` (see its [README](../../demo-worker/README.md)) |
| Host script | `./demo`, which runs `backend/tutor/demo/host.py` |
| Demo stack | `compose.demo.yaml` on top of `compose.yaml`: project `roadmap-tutor-demo`, port 8100, its own image and volumes |
| Settings, seed, ledger | `~/RoadmapTutor/demo/` (outside the repo) |

The owner's own stack can keep running meanwhile; the demo is a separate Compose project.

## One-time setup

Do these in order.

### 1. Tailscale and Funnel

1. Install Tailscale and sign in.
2. Run `tailscale funnel 8100` once and follow the prompt to approve Funnel for your tailnet. Stop it again with
   Ctrl+C; `./demo up` starts and stops the Funnel itself.
3. Note your machine's address, `<machine>.<tailnet>.ts.net` (`tailscale status --json` shows it as `DNSName`).

### 2. A GitHub token for the demo

Create a new fine-grained token for **public repositories only, read-only**. Don't reuse your own token: it may reach
private repositories, and a visitor could ask the tutor about them.

### 3. The demo settings file

```bash
mkdir -p ~/RoadmapTutor/demo && cp docker/demo.env.example ~/RoadmapTutor/demo/demo.env
```

Fill it in. Use keys made for the demo and never copy `backend/.env` here. `./demo` reads this file from
`~/RoadmapTutor/demo/demo.env`, or from `$DEMO_ENV_FILE` when that is set, and never reads `backend/.env`.

- `TESTFORGE_FOUNDRY_ENDPOINT`, `TESTFORGE_FOUNDRY_API_KEY`, `FOUNDRY_HAIKU_DEPLOYMENT` (the deployment name must
  have a price, see [Before the first public run](#before-the-first-public-run)).
- `YOUTUBE_API_KEY`, `CONTEXT7_API_KEY`, and the new `GITHUB_TOKEN`.
- `TRANSCRIPT_ROUTES=captions,whisper`. Don't add `gemini`.
- `PUBLIC_BASE_URL=https://<machine>.<tailnet>.ts.net`. No port and no trailing slash: an explicit `:443` breaks the
  `Origin` check. If you leave it empty, `./demo up` prints the line to add.
- `DEMO_WORKER_URL` and `DEMO_SHARED_SECRET`, filled in after the next step. Without both, `./demo up` still works
  but prints the visitor link instead of posting it to a Worker.

The demo refuses to start if the file sets `PREMIUM_PASSCODE` or `GEMINI_API_KEY`.

### 4. The Worker

From `demo-worker/` (run `npm install` first):

1. Create a bot with BotFather and send it one message.
2. Get your chat id. Enter the token so it isn't saved in your shell history:

   ```bash
   read -s TELEGRAM_BOT_TOKEN; export TELEGRAM_BOT_TOKEN
   npm run chat-id
   ```

   It prints `<chat id>` and the sender's first name. `unset TELEGRAM_BOT_TOKEN` afterwards.
3. `npx wrangler login`.
4. In `wrangler.toml`, uncomment `OWNER_TZ` and set your IANA zone (for example `Europe/London`). It sets the clock
   times in the Telegram summary; the default is `Europe/London`.
5. `npm run deploy`. If it complains about skipped install scripts, run `npm approve-scripts` in `demo-worker/` for the
   packages npm names (or `--all`), then deploy again. Deploy before setting the secrets: on a Worker that doesn't
   exist yet, `wrangler secret put` asks whether to create a draft Worker.
6. Set the three secrets. Wrangler prompts for each value:

   ```bash
   npx wrangler secret put TELEGRAM_BOT_TOKEN
   npx wrangler secret put TELEGRAM_CHAT_ID
   npx wrangler secret put DEMO_SHARED_SECRET
   ```

   Generate the shared secret with `openssl rand -hex 32` and keep it for the next step. Each `secret put` takes
   effect on the deployed Worker; no second deploy is needed.
7. Put the printed `https://<your-worker>.workers.dev` address into `demo.env` as `DEMO_WORKER_URL`, and the same
   secret value as `DEMO_SHARED_SECRET`.

Keep the laptop's clock synced (automatic time on). `./demo` signs each call with the current time and the Worker
refuses a signature more than 60 seconds off with `401`, so a clock that has drifted shows up as
`Worker /live failed after 4 attempts (HTTP 401)` and no visitor gets the link.

### 5. The waiting page

In the portfolio repo, set `WORKER_URL` (and `VIDEO_ID`, see [below](#changing-the-video-or-the-copy)) at the top of
the script in `demo/roadmap-tutor/index.html`. Review the change yourself, then push. Until `WORKER_URL` is set the
page makes no network calls and shows its "can't be reached" message.

### 6. The demo seed

With your own stack running (`docker compose up -d --wait`) and the Kubernetes roadmap ingested, run
`./demo snapshot` once. `./demo up` refuses to start without the seed it writes. Which off-topic GitHub READMEs to
leave out with `--exclude-url PREFIX` is your decision: look through the roadmap's documents and pick the prefixes
you don't want a visitor to see. See [Commands](#commands).

## Commands

Run them from the repo root.

```bash
./demo snapshot [--exclude-url PREFIX ...]
./demo up
./demo down
./demo status
```

**`./demo snapshot`** exports the Kubernetes roadmap from your own running stack to
`~/RoadmapTutor/demo/seed.jsonl.gz`: the roadmap, its documents, sections and points in the search index, and none of
your sessions, memory, facts, approvals or other roadmaps. Repeat `--exclude-url` to leave out documents whose URL
starts with a prefix (for example off-topic READMEs). It prints `Wrote <path> (<n> bytes).`. If the export fails it
prints that the old seed is kept and exits 1. Run it again only when you want a fresh seed. Your own stack has to be
up.

**`./demo up`** stays in the foreground for the whole demo:

1. Checks the month's spend and the settings (see [Troubleshooting](#troubleshooting)).
2. Builds and starts the demo stack (`Starting the demo stack (this builds the image the first time)...`).
3. Imports the seed and starts a demo with a budget of `min($1, $10 minus this month's spend)`.
4. Opens the Funnel on port 8100 and posts the URL and the one-time ticket to the Worker (`Live. The waiting page has
   the visitor link.`). Without a Worker it prints the link instead.
5. Prints `Sign-in window closes at <time>. Budget $1.00. Ctrl-C ends the demo.`, then a status line once a minute:
   `demo: 44:10 left · $0.12 of $1.00 spent` (before sign-in it reads `demo: sign-in window closes in 9:30 · ...`).
   It also posts milestones to the Worker for the Telegram summary (`progress: visitor signed in`, `added roadmap`,
   `ingestion finished`, `80% of the budget used`, `5 minutes left`).
6. When the demo ends (`The demo ended (time|budget|no_signin).`) it keeps the Funnel up for 45 seconds so the
   visitor's page shows that it ended, then tears down. Ctrl+C, the terminal closing or an error tear down at once.

If `./demo up` fails before it posts `/live` (or you run `./demo down` then), the visitor who asked keeps waiting: the
Telegram summary gets `./demo stopped before going live (<reason>)` and the next `./demo up` still reaches them.

Teardown posts `/offline`, turns the Funnel off, runs `docker compose down -v` on the demo project and appends the
spend to the ledger (`Recorded $0.71 (time). This month: $3.40 of $10.00.`). A step that fails is printed in red as
`teardown n/4: ...` and the script exits 1; fix the cause and run `./demo down`.

**`./demo down`** runs the same teardown from any state, for when the terminal was closed or the laptop slept. It is
safe to repeat and prints `Nothing of the demo is running.` when there is nothing to stop. If the demo's spend can't
be read it records the whole $1, never less, and it doesn't record a demo twice.

**`./demo status`** prints three lines and no demo details:

```
demo stack: up|down|unknown
funnel 8100: on|off|unknown
this month: $3.40 of $10.00
```

The month total only includes demos that have ended. The spend of a running demo is in the status line that
`./demo up` prints.

Exit codes: `0` for a clean run; `1` when the demo failed or a teardown step failed; `2` when `./demo up` refuses to
start (nothing was started).

The first `./demo up` builds the demo image, with local Whisper, while nobody is waiting. That takes a while and the
visitor's page is waiting on you. Run `./demo up` once privately before you advertise the card, then press Ctrl+C. The image stays cached for the next run.

Whisper models download again on every demo, because the demo's volumes are deleted.

## Limits and what a visitor can do

| Limit | Value |
|---|---|
| Time to sign in after `./demo up` goes live | 10 minutes |
| Demo length | 45 minutes after sign-in |
| Spend per demo | $1 (Claude Haiku calls) |
| Spend per month | $10 across all demos, from the ledger `~/RoadmapTutor/demo/ledger.jsonl` |
| Visitors at a time | one |

A visitor lands signed in, with a banner counting down the time. They can chat with the tutor about the Kubernetes
roadmap, and add **one** extra roadmap, which is ingested and can be studied. A second one is refused with "A demo can
add one new roadmap." When the budget is used up, model calls stop with "This demo's budget is used up." and the demo
ends. When it ends, the app shows "This demo has ended." with a link back to the portfolio. A sign-in link works once;
a used or expired one says "This link was already used or has expired."

A visitor can't use the MCP endpoints or OAuth (`/mcp/*` is not served), there is no passcode to enter (the visitor's
pass is the only way in), notes export is off, and the Gemini transcript route is off. Nothing a visitor does touches
your own databases.

## Which keys the demo stack has

The demo stack reads its own settings file, never your `backend/.env`. A visitor never sees a key, but can use
whatever a key unlocks through the app.

| Key | In the demo | Reason |
|---|---|---|
| Anthropic (model) | Yes | Needed; capped at $1 per demo and $10 per month. |
| `YOUTUBE_API_KEY` | Yes | Only its daily quota is at stake. |
| `CONTEXT7_API_KEY` | Yes | Free documentation lookups; only quota at stake. |
| `GITHUB_TOKEN` | A **new** fine-grained token, public repositories only, read-only | Your own token may reach private repos, which a visitor could then ask the tutor about. |
| `YTDLP_COOKIES_BROWSER` (the `ytdlp_cookies` transcript route) | Allowed (owner's decision, 2026-12-03), but see below | You accept YouTube requests being made as your signed-in account, given the expected handful of visitors. |
| `GEMINI_API_KEY` (the `gemini` transcript route) | Off | It spends money outside the $1 meter and is not Haiku. Videos without captions fall back to local Whisper. |

The cookies route can't work in this setup: the container mounts no browser profile, so yt-dlp can't read your
cookies inside it. The example file uses `captions,whisper` instead. Adding `ytdlp_cookies` needs extra setup (a
mounted profile or an exported cookie file) that isn't built.

## Safety notes

- **Keep Workers observability and tracing off** for the demo Worker. The Worker's outbound Telegram requests have the
  bot token in the URL, so logging or tracing them would store the token.
- **Optional:** add a Cloudflare WAF rate-limiting rule on `/status`, which the waiting page polls. The Worker already
  limits `/request` (5 an hour per client, and 20 new requests an hour overall), `/lead` and `/event`.
- **The Durable Object keeps 30 days of history.** It uses SQLite storage, which Cloudflare keeps for point-in-time
  recovery for 30 days, so deleted state (the request log lines, the rate-limit counters and their salt) stays
  recoverable that long. Only your Cloudflare account can read or restore it. Lead emails are never stored.
- **`./demo up` builds whatever is in the working tree**: any branch, uncommitted changes included. Check out what you
  mean to show first.
- **The cost gate checks before a call, not during it**, so concurrent calls can overshoot $1 by a few cents.
- The demo stack's volumes, including everything the visitor added, are deleted at teardown.
- Only the demo port is on the Funnel (`tailscale funnel 8100`), and `./demo down` turns it off.

## Changing the video or the copy

The waiting page is `demo/roadmap-tutor/index.html` in the portfolio repo. Three constants sit at the top of its
script:

```js
var WORKER_URL = "";   // the https://<your-worker>.workers.dev address, no trailing slash
var VIDEO_ID = "";     // the YouTube video id (the part after v=), unlisted is fine; empty shows "coming soon"
var README_URL = "https://github.com/Arubad/SDE_agent#roadmap-tutor-platform";
```

With `VIDEO_ID` empty the "Watch the pre-recorded project instead" button shows "Walkthrough video coming soon.
In the meantime, read the README." The video plays through `youtube-nocookie.com`.

The copy is in the same file, in the `<section class="view">` blocks and the `copy` object that screen readers
announce. Change both together. The strings today:

| State | Text |
|---|---|
| waiting | Trying to contact the owner to set up the demo tunnel… |
| live (banner, video playing) | The live demo is ready, with the button "Open the live demo" |
| live (redirect) | The live demo is ready, then "Opening…" |
| unavailable (after 10 minutes, or too many requests) | The owner couldn't be reached right now and will contact you soon |
| busy | A demo is in progress, try again in a bit |
| busy, then free again | The demo is free now, with the button "Try again" |
| ended (after the visitor's demo) | This demo has ended. Thanks for trying it! |
| error | The demo service can't be reached right now. Retrying… |
| polling stopped (after an hour) | Check again |
| video button | Watch the pre-recorded project instead |
| email form | Your email, so the owner can reach you |

The page polls every 4 seconds while the visitor's request waits or is live, and every 60 seconds in the unavailable,
busy and free views; after an hour of the slower polling it stops and shows "Check again". When the page is shown
again (phone unlocked, tab switched back, Back button) it polls at once, and if the Worker dropped the visitor's
request meanwhile, or a demo went live that nobody holds, it asks again by itself, at most 3 times per page load.

After a change, push the portfolio and check `https://arubad.github.io/demo/roadmap-tutor/?v=2` (bump the number to
get past the cache).

## Before the first public run

Checks for you to do, once, with the real setup:

1. **Funnel headers.** Funnel should add the visitor's address to `X-Forwarded-For` and keep the original `Host`. The
   sign-in lockout counts failures per that address, and without the header it doesn't count at all. Look at one
   request's headers once (the demo api's logs, or a throwaway request) to confirm.
2. **Spend is metered.** Run `./demo up`, sign in and take one tutor turn. The status line should then show more than
   `$0.00 spent`. If it stays at $0, the model name the API returns isn't priced: add an alias for it in
   `PRICE_TABLE_JSON` in `demo.env` (a JSON object of model name to `input`, `output`, `cache_read`,
   `cache_write_5m`, `cache_write_1h` USD per million tokens; see `backend/core/cost.py`).
3. **No stray keys.** While a demo runs, list the variable **names** in the demo api container's environment.
   This prints names only, never values (a plain `docker inspect` would print the API keys); the template cuts each
   entry at its first `=` inside Docker, so no part of a value reaches the terminal:

   ```bash
   docker inspect -f '{{range .Config.Env}}{{println (index (split . "=") 0)}}{{end}}' \
     $(docker ps -q --filter label=com.docker.compose.project=roadmap-tutor-demo \
                    --filter label=com.docker.compose.service=api)
   ```

   `PREMIUM_PASSCODE` and `GEMINI_API_KEY` must not be in the list.
4. **Redeem works through Funnel.** Open the printed link from another network: you should land signed in with no
   `413` ("Request body too large.").
5. **Funnel on and off.** `tailscale funnel status --json` shows a proxy to `http://127.0.0.1:8100` (under
   `"Foreground"`) while the demo runs and `{}` afterwards, and `./demo down` turns it off. Use `--json`: on Tailscale
   1.106 the plain `tailscale funnel status` doesn't list a foreground Funnel and says "No serve config" while it is
   live. `pgrep -ifl funnel` should also find nothing after teardown.
6. **Signed smoke test against the deployed Worker.** With the demo stopped, from the repo root:

   ```bash
   backend/venv/bin/python - <<'EOF'
   from datetime import datetime, timedelta, timezone
   import httpx
   from backend.tutor.demo.host import env_file, read_env
   from backend.tutor.demo.worker_client import WorkerClient

   env = read_env(env_file())
   w = WorkerClient(env["DEMO_WORKER_URL"], env["DEMO_SHARED_SECRET"], httpx.Client(timeout=10))
   deadline = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
   print("live", w.live(url="https://example.invalid/#demo=smoke", signin_deadline=deadline, budget_usd=1.0))
   print("progress", w.progress("smoke test"))
   print("offline", w.offline("owner", 0.0, 0.0))
   EOF
   ```

   All three should print `True`, and your Telegram chat should show one summary message that updates. Then wait a
   minute without calling the Worker again: the summary must end with the line
   `demo ended: owner · spent $0.00 · month $0.00 of $10` (when the three calls beat Telegram, that final summary
   can come as a second silent message instead of an edit). The Worker answers before its Telegram calls finish, so
   this last update, with no call after it, is the only check that those calls complete once the reply has gone.
7. **End to end from a phone on mobile data**, with the portfolio page pushed:
   1. The Telegram message arrives when you tap the card.
   2. You run `./demo up` and the phone is redirected and signed in.
   3. On a second try, start the video first: the banner appears instead of a redirect.
   4. On a third try, close the tab before starting: a "Visitor left before the demo" message arrives within about 2
      minutes.
   5. On a fourth try, lock the phone for 3 minutes while it waits, then unlock it: Telegram shows "Visitor left
      before the demo", then a new request, and the page is waiting again; `./demo up` still reaches it.
   6. Afterwards `./demo status` shows the stack down and the Funnel off.

## Troubleshooting

`./demo up` exits with `2` and starts nothing when:

- `This month's demo spend is $10.00, the cap is $10.00. Not starting.` The month's ledger is full (it is per
  calendar month). Also `Less than a cent of this month's demo budget is left. Not starting.`
- `Cannot read the ledger: ...` The ledger file is damaged; check `~/RoadmapTutor/demo/ledger.jsonl`.
- `<path> is missing: copy docker/demo.env.example there and fill it in.` See [setup step 3](#3-the-demo-settings-file).
- `PUBLIC_BASE_URL is empty in <path>. Add this line, then run ./demo up again:` followed by the line to add. If
  Tailscale can't name the machine it says `... and tailscale status --json gave no name.` instead.
- `No seed at <path>: run ./demo snapshot first.`
- `A demo container exists or port 8100 is on the Funnel: run ./demo down first.` A stopped demo container counts
  too. Run `./demo down`, then `./demo up`.

Other failures end the demo through teardown and exit `1`: `compose up failed (the api's last log lines are above)`
(read the 40 log lines it prints; a settings error such as a refused key shows up here), `import-seed failed`,
`demo start failed`, `the Worker did not accept /live, so no visitor can get the link`, `the Funnel does not serve
port 8100`, and `demo status failed 3 times in a row`. After any of them, `./demo status` and `./demo down` tell you
what is left.

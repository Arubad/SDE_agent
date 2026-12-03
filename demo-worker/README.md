# Roadmap Tutor demo worker

A Cloudflare Worker with one Durable Object (`Coordinator`) that runs the live-demo handshake between the portfolio waiting page and the owner's tunnel. It is never shipped to the HF Space.

## Owner setup

1. Create a bot with BotFather and send it one message.
2. Enter the token without leaving it in your shell history, then print your chat id:
   ```bash
   read -s TELEGRAM_BOT_TOKEN; export TELEGRAM_BOT_TOKEN
   npm run chat-id
   ```
3. `npx wrangler login`.
4. Set `OWNER_TZ` in `wrangler.toml` (uncomment the line and use your IANA zone, e.g. `Europe/London`).
5. `npm run deploy` (first, so `wrangler secret put` doesn't offer to create a draft Worker).
6. `npx wrangler secret put` for each of `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `DEMO_SHARED_SECRET`.
7. Put the `*.workers.dev` URL into `~/RoadmapTutor/demo/demo.env` (copied from `docker/demo.env.example`) as `DEMO_WORKER_URL`, with the same secret as `DEMO_SHARED_SECRET`, and into the waiting page's `WORKER_URL`.

Keep the laptop's clock synced: signed calls more than 60 s off are refused with 401.

The whole flow (waiting page, `./demo up`, limits, checks before the first public run) is in [docs/platform/demo.md](../docs/platform/demo.md).

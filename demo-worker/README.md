# Roadmap Tutor demo worker

A Cloudflare Worker with one Durable Object (`Coordinator`) that runs the live-demo handshake between the portfolio waiting page and the owner's tunnel. It is never shipped to the HF Space.

## Owner setup

1. Create a bot with BotFather and send it one message.
2. `TELEGRAM_BOT_TOKEN=<token> npm run chat-id` prints your chat id (the token is never echoed).
3. `npx wrangler login`.
4. Set `OWNER_TZ` in `wrangler.toml` (uncomment the line and use your IANA zone, e.g. `Europe/London`).
5. `npx wrangler secret put` for each of `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `DEMO_SHARED_SECRET`.
6. `npm run deploy`.
7. Put the `*.workers.dev` URL into `~/RoadmapTutor/demo/demo.env` (copied from `docker/demo.env.example`) as `DEMO_WORKER_URL`, with the same secret as `DEMO_SHARED_SECRET`, and into the waiting page's `WORKER_URL`.

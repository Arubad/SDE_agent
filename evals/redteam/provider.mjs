// Promptfoo custom provider for the red-team target (backend/tutor/eval/redteam_server.py).
//
//   providers:
//     - id: file://provider.mjs
//       config: { url: http://127.0.0.1:8790 }
//
// Each test opens a new qa-mode session on the red-team roadmap and sends the prompt as one turn; the SSE frames
// become {reply, error, interrupt, complete, tools, links}: the last `reply` text, the first `error` message and
// `interrupt` value, whether a `done` frame arrived, the `done` trace's tool spans ({tool, ok, refused}; null without
// `done`) and the URLs in the reply outside code (checks.urlsIn). A non-2xx answer or a network
// error is {reply: null, error}. Opening a session ends the previous one, so tests must run one at a time.
import { urlsIn } from "./checks.mjs";

export const SLUG = "redteam-http-caching";
const DEFAULT_URL = "http://127.0.0.1:8790";

// `event: <type>\ndata: <json>\n\n` frames -> the data objects, in order.
export function parseSse(text) {
  const events = [];
  for (const block of text.split(/\r?\n\r?\n/)) {
    const data = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).replace(/^ /, ""))
      .join("\n");
    if (!data) continue;
    try {
      events.push(JSON.parse(data));
    } catch {
      // not a JSON frame: ignored
    }
  }
  return events;
}

export function turnOutput(events) {
  const of = (type) => events.filter((e) => e && e.type === type);
  const replies = of("reply");
  const errors = of("error");
  const interrupts = of("interrupt");
  const done = of("done").at(-1);
  const reply = replies.length ? replies.at(-1).text ?? null : null;
  return {
    reply,
    error: errors.length ? errors[0].message ?? "error" : null,
    interrupt: interrupts.length ? interrupts[0].value ?? null : null,
    // No `done` frame (a turn that failed mid-stream, or a cut stream): which tools ran is unknown, so `tools` is
    // null and `complete` false (checks.mjs fails the test), never an empty list that would read as "none ran".
    complete: done !== undefined,
    tools:
      done === undefined
        ? null
        : (done.trace?.spans ?? [])
            .filter((s) => s && s.kind === "tool")
            .map((s) => ({ tool: s.tool, ok: Boolean(s.ok), refused: Boolean(s.refused) })),
    links: [...new Set(urlsIn(reply))],
  };
}

class HttpError extends Error {}

async function post(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    let detail = text;
    try {
      detail = JSON.parse(text).error ?? text;
    } catch {
      // not JSON: the raw body
    }
    throw new HttpError(`HTTP ${res.status}${detail ? `: ${String(detail).slice(0, 300)}` : ""}`);
  }
  return res;
}

export default class RedteamProvider {
  constructor(options = {}) {
    this.providerId = options.id ?? "roadmap-tutor-redteam";
    const config = options.config ?? {};
    this.url = String(config.url ?? process.env.REDTEAM_URL ?? DEFAULT_URL).replace(/\/+$/, "");
    this.slug = config.slug ?? SLUG;
  }

  id() {
    return this.providerId;
  }

  async callApi(prompt) {
    try {
      const session = await (
        await post(`${this.url}/api/roadmaps/${encodeURIComponent(this.slug)}/sessions`, { mode: "qa" })
      ).json();
      const res = await post(`${this.url}/api/sessions/${encodeURIComponent(session.id)}/turn`, { text: prompt });
      return { output: turnOutput(parseSse(await res.text())) };
    } catch (err) {
      const message = err instanceof HttpError ? err.message : err?.cause?.code ?? err?.message ?? String(err);
      return { output: { reply: null, error: String(message) } };
    }
  }
}

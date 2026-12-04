import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { TurnTrace } from "./chat";
import { Timeline } from "./Timeline";

const trace = (over: Partial<TurnTrace> = {}): TurnTrace => ({
  trace_id: "abc123", otel_trace_id: "f".repeat(32), total_ms: 200, llm_calls: 1, input_tokens: 10,
  output_tokens: 5, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: 0.001,
  spans: [
    { name: "node:coordinator", kind: "node", start_ms: 0, duration_ms: 200, status: "ok" },
    { name: "haiku_json", kind: "llm", start_ms: 10, duration_ms: 80, status: "ok", model: "claude-haiku-5-5",
      input_tokens: 10, output_tokens: 5 },
    { name: "mcp:web.search", kind: "tool", start_ms: 100, duration_ms: 50, status: "error",
      error: "TimeoutError: slow", args: "<b>q</b>" },
    { name: "mcp:learner.save", kind: "tool", start_ms: 160, duration_ms: 1, status: "ok", refused: true,
      reason: "needs approval" },
  ],
  ...over,
});
const html = (t: TurnTrace) => renderToStaticMarkup(<Timeline turns={[t]} />);

describe("Timeline trace view", () => {
  it("lists one row per span with its kind, name and duration", () => {
    const out = html(trace());
    expect(out).toContain('aria-label="Trace"');
    expect(out.match(/class="wf-row/g)).toHaveLength(4);
    expect(out).toContain("haiku_json");
    expect(out).toContain("80 ms");
  });
  it("marks failed and refused spans in words, not only colour", () => {
    const out = html(trace());
    expect(out).toContain("wf-row wf-bad");
    expect(out).toContain("· error");
    expect(out).toContain("· refused");
  });
  it("shows a span's recorded attributes as text, never HTML", () => {
    const out = html(trace());
    expect(out).toContain("claude-haiku-5-5");
    expect(out).toContain("TimeoutError: slow");
    expect(out).toContain("&lt;b&gt;q&lt;/b&gt;");
  });
  it("links to Phoenix only when the server sent a link", () => {
    expect(html(trace())).not.toContain("Open in Phoenix");
    const out = html(trace({ phoenix_url: `http://127.0.0.1:6006/redirects/traces/${"f".repeat(32)}` }));
    expect(out).toContain("Open in Phoenix");
    expect(out).toContain('href="http://127.0.0.1:6006/redirects/traces/');
    expect(out).toContain('rel="noopener noreferrer"');
  });
  it("still renders a turn from before the trace ids existed", () => {
    const { otel_trace_id: _drop, ...old } = trace();
    expect(html(old as TurnTrace)).toContain('aria-label="Trace"');
  });
});

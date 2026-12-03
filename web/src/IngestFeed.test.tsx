import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FeedLine } from "./api";
import { IngestFeed } from "./IngestFeed";
import { elapsedSeconds, followIngest, IngestHistory } from "./IngestProgress";

// storage.ts reads localStorage when it loads (via stream.ts); Node's own stub warns, so give it a real one first.
vi.hoisted(() => {
  const data = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, String(v)),
    removeItem: (k: string) => void data.delete(k),
  });
});

function line(id: number, over: Partial<FeedLine> = {}): FeedLine {
  return { id, at: "2026-12-03T12:04:01Z", actor: "page", text: `line ${id}`, level: "info", ...over };
}

const render = (props: Partial<Parameters<typeof IngestFeed>[0]> = {}) =>
  renderToStaticMarkup(<IngestFeed lines={[]} stage="fetch" elapsedS={252} spentUsd={0.0312} {...props} />);

describe("IngestFeed", () => {
  it("renders lines with actor and level class", () => {
    const html = render({
      lines: [line(1, { actor: "agent", text: "kb_status", level: "ok" }), line(2, { level: "warn" }), line(3, { level: "error" })],
    });
    expect(html).toContain("kb_status");
    expect(html).toMatch(/class="[^"]*feed-actor-agent[^"]*"[^>]*>agent</);
    expect(html).toContain("feed-line feed-ok");
    expect(html).toContain("feed-line feed-warn");
    expect(html).toContain("feed-line feed-error");
    expect(html).toMatch(/\d\d:\d\d:\d\d/);
  });

  it("renders markup as text", () => {
    const html = render({ lines: [line(1, { text: "<b>x</b>" })] });
    expect(html).toContain("&lt;b&gt;x&lt;/b&gt;");
    expect(html).not.toContain("<b>x</b>");
  });

  it("caps rendered lines at 500", () => {
    const lines = Array.from({ length: 650 }, (_, i) => line(i + 1));
    const html = render({ lines });
    expect(html.match(/class="feed-line /g)).toHaveLength(500);
    expect(html).toContain("Show 150 earlier lines");
    expect(html).toContain("line 650");
    expect(html).not.toContain("line 150<");
    expect(html).toContain("line 151<");
  });

  it("marks finished stages", () => {
    const html = render({ stage: "embed" });
    expect(html).toContain("✓ Plan");
    expect(html).toContain("✓ Fetch &amp; transcribe");
    expect(html).not.toContain("✓ Chunk");
    expect(html).toMatch(/feed-chip feed-chip-on[^>]*>Chunk &amp; embed/);
    for (const l of ["Check gaps", "Ready"]) expect(html).toContain(l);
  });

  it("shows elapsed and spend, and omits spend when unknown", () => {
    expect(render()).toContain("04:12 elapsed · $0.031 spent");
    const html = render({ spentUsd: undefined });
    expect(html).toContain("04:12 elapsed");
    expect(html).not.toContain("spent");
  });
});

function sse(frames: string[]): Response {
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      for (const f of frames) c.enqueue(new TextEncoder().encode(f));
      c.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

const step = (id: number) => `id: ${id}\nevent: step\ndata: ${JSON.stringify(line(id))}\n\n`;
const progress = `event: progress\ndata: {"status": "ingesting", "jobs": {}, "resources": [], "spent_usd": 0.01}\n\n`;

describe("followIngest", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("reconnects with ?after=<last id> and shows each line exactly once", async () => {
    fetchMock
      .mockResolvedValueOnce(sse([step(1), step(2), progress]))
      .mockResolvedValueOnce(sse([step(2), step(3), `event: done\ndata: {"status": "ready"}\n\n`]));
    const shown: number[] = [];
    let settled = "";

    await followIngest(
      "k8s",
      {
        onLines: (ls) => shown.push(...ls.map((l) => l.id)),
        onProgress: () => {},
        onDone: (s) => (settled = s),
      },
      new AbortController().signal,
      { sleep: async () => {} },
    );

    const urls = fetchMock.mock.calls.map((c) => c[0]);
    expect(urls).toEqual(["/api/roadmaps/k8s/events?after=0", "/api/roadmaps/k8s/events?after=2"]);
    expect(shown).toEqual([1, 2, 3]);
    expect(settled).toBe("ready");
  });
});

describe("elapsedSeconds", () => {
  const at = (iso: string) => line(1, { at: iso });
  const lines = [at("2026-12-03T12:00:00Z"), at("2026-12-03T12:05:00Z"), at("2026-12-03T12:30:00Z")];
  const now = Date.parse("2026-12-03T12:31:00Z");

  it("counts from the current run's start, not the roadmap's first line", () => {
    expect(elapsedSeconds(lines, "2026-12-03T12:29:00Z", false, now)).toBe(120);
    expect(elapsedSeconds(lines, "2026-12-03T12:29:00Z", true, now)).toBe(60); // ends at the last line
  });

  it("falls back to the first line without a run start", () => {
    expect(elapsedSeconds(lines, null, true, now)).toBe(1800);
    expect(elapsedSeconds(lines, undefined, false, now)).toBe(1860);
  });

  it("is zero with neither a run start nor a line", () => {
    expect(elapsedSeconds([], null, false, now)).toBe(0);
    expect(elapsedSeconds([], "2026-12-03T12:30:00Z", false, now)).toBe(60);
  });
});

describe("IngestHistory", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("offers the feed on the report screen, collapsed, without opening a stream until asked", () => {
    const html = renderToStaticMarkup(<IngestHistory slug="k8s" onUnauthorized={() => {}} />);
    expect(html).toMatch(/^<details[^>]*data-testid="ingest-history"/);
    expect(html).not.toMatch(/^<details[^>]*\sopen/);
    expect(html).toContain("<summary>How this roadmap was built</summary>");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

import { describe, expect, it } from "vitest";
import {
  initialState, request, status, event, live, progress, offline, tick, MAX_LINES,
  type State,
} from "../src/machine";

const T = 1_700_000_000_000;
const MIN = 60_000;
const idle = initialState();
const requested = (at = T): State => request(idle, at, "v1").state;
const liveFor = (): State => live(requested(), T + MIN, { url: "https://x.trycloudflare.com", signinDeadline: "2026-12-03T10:00:00Z", budgetUsd: 2 }).state;
const texts = (s: State) => s.lines.map((l) => l.text);

describe("request", () => {
  it("idle -> requested, increments requestNo, notifies and summarises", () => {
    const r = request(idle, T, "v1");
    expect(r.state.phase).toBe("requested");
    expect(r.state.requestNo).toBe(1);
    expect(r.state.visitor).toBe("v1");
    expect(texts(r.state)).toEqual(["requested: run ./demo up within 10 min"]);
    expect(r.effects).toEqual([{ kind: "notify", text: "Live demo request #1" }, { kind: "summary" }]);
    expect(r.reply.status).toBe("requested");
  });
  it("live before request then visitor arrives", () => {
    const w = live(idle, T, { url: "u", signinDeadline: "d", budgetUsd: 2 });
    expect(w.state.phase).toBe("live_waiting");
    const r = request(w.state, T + MIN, "v9");
    expect(r.state.phase).toBe("live");
    expect(r.state.visitor).toBe("v9");
    expect(texts(r.state).at(-1)).toBe("visitor arrived; demo already live");
    expect(r.reply).toMatchObject({ status: "live", url: "u", signinDeadline: "d" });
  });
  it("requested or live reply busy", () => {
    expect(request(requested(), T, "v2").reply.status).toBe("busy");
    expect(request(requested(), T, "v2").effects).toEqual([]);
    expect(request(liveFor(), T, "v2").reply.status).toBe("busy");
  });
});

describe("demoNo (R-P3-8)", () => {
  it("increments on idle->requested and idle->live_waiting, not on live_waiting->live", () => {
    const r = request(idle, T, "v1").state;
    expect(r.demoNo).toBe(1);
    const w = live(idle, T, { url: "u", signinDeadline: "d", budgetUsd: 1 }).state;
    expect(w.demoNo).toBe(1);
    expect(w.requestNo).toBe(0);
    expect(request(w, T, "v2").state.demoNo).toBe(1);
    const ended = offline(live(r, T, { url: "u", signinDeadline: "d", budgetUsd: 1 }).state, T, { reason: "owner", spentUsd: 0, monthUsd: 0 }).state;
    expect(request(ended, T, "v3").state).toMatchObject({ demoNo: 2, requestNo: 2 });
  });
  it("holder requesting again gets its status, not busy", () => {
    const r = request(requested(), T + 5000, "v1");
    expect(r.reply).toEqual({ status: "requested", requestedAt: T, elapsedS: 5 });
    expect(r.effects).toEqual([]);
    expect(r.state.lastPollAt).toBe(T + 5000);
    expect(request(liveFor(), T + 2 * MIN, "v1").reply.status).toBe("live");
    expect(request(liveFor(), T + 2 * MIN, "v1").reply.url).toBe("https://x.trycloudflare.com");
  });
});

describe("status", () => {
  it("updates lastPollAt for the visitor only", () => {
    expect(status(requested(), T + 5000, "v1").state.lastPollAt).toBe(T + 5000);
    expect(status(requested(), T + 5000, "v2").state.lastPollAt).toBe(T);
  });
  it("replies requested with requestedAt and elapsedS", () => {
    expect(status(requested(), T + 5000, "v1").reply).toEqual({ status: "requested", requestedAt: T, elapsedS: 5 });
  });
  it("url only for the requester", () => {
    const s = liveFor();
    const mine = status(s, T + 2 * MIN, "v1").reply;
    expect(mine.status).toBe("live");
    expect(mine.url).toBe("https://x.trycloudflare.com");
    expect(mine.signinDeadline).toBe("2026-12-03T10:00:00Z");
    const other = status(s, T + 2 * MIN, "v2").reply;
    expect(other).toEqual({ status: "busy" });
    expect(status(s, T, undefined).reply).toEqual({ status: "busy" });
  });
  it("other visitors see busy while requested, idle when nobody holds", () => {
    expect(status(requested(), T, "v2").reply).toEqual({ status: "busy" });
    expect(status(idle, T, "v2").reply).toEqual({ status: "idle" });
  });
  it("a live demo nobody holds is reported as open (R-P3-19)", () => {
    const w = live(idle, T, { url: "u", signinDeadline: "d", budgetUsd: 1 }).state;
    expect(status(w, T, "v2").reply).toEqual({ status: "open" });
    expect(status(w, T, undefined).reply).toEqual({ status: "open" });
    expect(status(w, T, "v2").reply.url).toBeUndefined();
    // A visitor whose request was dropped sees open too, and is let in by requesting again.
    const dropped = tick(requested(), T + 2 * MIN).state;
    const w2 = live(dropped, T + 3 * MIN, { url: "u", signinDeadline: "d", budgetUsd: 1 }).state;
    expect(status(w2, T + 3 * MIN, "v1").reply).toEqual({ status: "open" });
    expect(request(w2, T + 3 * MIN, "v1b").reply.status).toBe("live");
  });
});

describe("event", () => {
  it("appends a readable line for the matching visitor", () => {
    const r = event(liveFor(), T, "v1", "video_started");
    expect(texts(r.state).at(-1)).toBe("started the walkthrough video");
    expect(r.effects).toEqual([{ kind: "summary" }]);
    expect(texts(event(liveFor(), T, "v1", "video_finished").state).at(-1)).toBe("finished the walkthrough video");
    expect(texts(event(liveFor(), T, "v1", "banner_clicked").state).at(-1)).toBe("clicked the demo banner");
    expect(texts(event(liveFor(), T, "v1", "page_closed").state).at(-1)).toBe("closed the page");
  });
  it("events from another visitor are ignored", () => {
    const s = liveFor();
    const r = event(s, T, "v2", "video_started");
    expect(r.state).toEqual(s);
    expect(r.effects).toEqual([]);
  });
  it("page_closed while requested abandons like tick, and finalises the summary (R-P3-26)", () => {
    const r = event(requested(), T + 10_000, "v1", "page_closed");
    expect(r.state.phase).toBe("idle");
    expect(r.state.requestNo).toBe(1);
    expect(r.effects).toEqual([{ kind: "notify", text: "Visitor left before the demo (#1)" }, { kind: "summary" }]);
    expect(r.snapshot?.lines.at(-1)).toEqual({ at: T + 10_000, text: "visitor left before the demo" });
  });
});

describe("owner transitions", () => {
  const body = { url: "u", signinDeadline: "d", budgetUsd: 2 };
  it("live: requested -> live", () => {
    const r = live(requested(), T + MIN, body);
    expect(r.state).toMatchObject({ phase: "live", liveAt: T + MIN, url: "u", signinDeadline: "d", budgetUsd: 2, visitor: "v1" });
    expect(texts(r.state).at(-1)).toBe("demo live (you ran ./demo up)");
    expect(r.effects).toEqual([{ kind: "summary" }]);
  });
  it("live: idle -> live_waiting", () => {
    expect(live(idle, T, body).state.phase).toBe("live_waiting");
  });
  it("live is idempotent (R-P3-2)", () => {
    const s = liveFor();
    const again = live(s, T + 5 * MIN, { url: "https://x.trycloudflare.com", signinDeadline: "d2", budgetUsd: 3 });
    expect(again.state.phase).toBe("live");
    expect(again.state.liveAt).toBe(s.liveAt);
    expect(again.state.signinDeadline).toBe("d2");
    expect(again.state.budgetUsd).toBe(3);
    expect(again.state.lines).toEqual(s.lines);
    expect(again.effects).toEqual([]);
    const w = live(idle, T, body).state;
    const w2 = live(w, T + MIN, body);
    expect(w2.state).toEqual(w);
    expect(w2.effects).toEqual([]);
  });
  it("live with a different url while live resets liveAt: a restarted demo gets its own 60 min (R-P3-26)", () => {
    const s = liveFor();
    const restarted = live(s, T + 30 * MIN, { url: "https://y.trycloudflare.com", signinDeadline: "d2", budgetUsd: 1 });
    expect(restarted.state).toMatchObject({ phase: "live", liveAt: T + 30 * MIN, url: "https://y.trycloudflare.com", signinDeadline: "d2" });
    expect(restarted.state.lines).toEqual(s.lines);
    expect(restarted.effects).toEqual([]);
    expect(tick(restarted.state, T + 61 * MIN).state.phase).toBe("live");
    expect(tick(restarted.state, T + 90 * MIN).state.phase).toBe("idle");
    const w = live(idle, T, body).state;
    expect(live(w, T + 20 * MIN, { ...body, url: "u2" }).state).toMatchObject({ phase: "live_waiting", liveAt: T + 20 * MIN, url: "u2" });
  });
  it("live_waiting -> live: a new request number and a buzz (R-P3-24)", () => {
    const prev = offline(liveFor(), T + 2 * MIN, { reason: "owner", spentUsd: 0, monthUsd: 0 }).state; // requestNo 1
    const w = live(prev, T + 3 * MIN, body).state;
    const r = request(w, T + 4 * MIN, "v9");
    expect(r.state.requestNo).toBe(2);
    expect(r.effects).toEqual([{ kind: "notify", text: "Visitor arrived (#2); demo already live" }, { kind: "summary" }]);
  });
  it("offline while requested keeps the request and notes it (R-P3-20)", () => {
    const s = requested();
    const r = offline(s, T + MIN, { reason: "error", spentUsd: 0, monthUsd: 1 });
    expect(r.state).toMatchObject({ phase: "requested", visitor: "v1", requestNo: 1, requestedAt: T, lastPollAt: T });
    expect(texts(r.state).at(-1)).toBe("./demo stopped before going live (error)");
    expect(r.effects).toEqual([{ kind: "summary" }]);
    expect(r.snapshot).toBeUndefined();
    expect(status(r.state, T + MIN, "v1").reply.status).toBe("requested");
    expect(live(r.state, T + 2 * MIN, body).state.phase).toBe("live");
    const retried = offline(r.state, T + MIN + 2000, { reason: "error", spentUsd: 0, monthUsd: 1 });
    expect(retried.state).toEqual(r.state);
    expect(retried.effects).toEqual([]);
  });
  it("progress appends the line", () => {
    const r = progress(liveFor(), T, "tunnel up");
    expect(texts(r.state).at(-1)).toBe("tunnel up");
    expect(r.effects).toEqual([{ kind: "summary" }]);
  });
  it("progress while idle is accepted and dropped", () => {
    const r = progress(idle, T, "x");
    expect(r.state).toEqual(idle);
    expect(r.effects).toEqual([]);
    expect(r.reply.ok).toBe(true);
  });
  it("offline resets and keeps requestNo", () => {
    const r = offline(liveFor(), T, { reason: "budget", spentUsd: 1.234, monthUsd: 3.5 });
    expect(r.state).toEqual({ phase: "idle", requestNo: 1, demoNo: 1, lines: [] });
    expect(r.effects).toEqual([{ kind: "summary" }]);
    expect(r.snapshot?.lines.at(-1)?.text).toBe("demo ended: budget · spent $1.23 · month $3.50 of $10");
  });
  it("offline while idle is a no-op", () => {
    const r = offline(idle, T, { reason: "owner", spentUsd: 0, monthUsd: 0 });
    expect(r.state).toEqual(idle);
    expect(r.effects).toEqual([]);
    expect(r.reply.ok).toBe(true);
  });
});

describe("tick", () => {
  it("abandon after 2 min without poll", () => {
    const r = tick(requested(), T + 2 * MIN);
    expect(r.state.phase).toBe("idle");
    expect(r.state.requestNo).toBe(1);
    expect(r.effects).toEqual([{ kind: "notify", text: "Visitor left before the demo (#1)" }, { kind: "summary" }]);
    expect(r.snapshot?.lines.at(-1)?.text).toBe("visitor left before the demo");
  });
  it("not abandoned just under 2 min", () => {
    expect(tick(requested(), T + 2 * MIN - 1).state.phase).toBe("requested");
  });
  it("poll keeps request alive past 2 min", () => {
    let s = requested();
    for (let t = 30_000; t <= 10 * MIN; t += 30_000) s = status(s, T + t, "v1").state;
    expect(tick(s, T + 10 * MIN + 30_000).state.phase).toBe("requested");
  });
  it("request expires at 30 min", () => {
    let s = requested();
    s = status(s, T + 30 * MIN - 1000, "v1").state;
    const r = tick(s, T + 30 * MIN);
    expect(r.state.phase).toBe("idle");
    expect(r.snapshot?.lines.at(-1)?.text).toBe("request expired");
    expect(r.effects).toEqual([{ kind: "summary" }]);
  });
  it("live clears at 60 min", () => {
    const s = liveFor();
    expect(tick(s, s.liveAt! + 60 * MIN - 1).state.phase).toBe("live");
    const r = tick(s, s.liveAt! + 60 * MIN);
    expect(r.state.phase).toBe("idle");
    expect(r.snapshot?.lines.at(-1)?.text).toBe("cleared: no /offline received");
  });
  it("live_waiting clears at 60 min", () => {
    const w = live(idle, T, { url: "u", signinDeadline: "d", budgetUsd: 1 }).state;
    expect(tick(w, T + 60 * MIN).state.phase).toBe("idle");
  });
  it("idle tick does nothing", () => {
    expect(tick(idle, T).state).toEqual(idle);
  });
});

describe("lines cap", () => {
  it("keeps only the last MAX_LINES", () => {
    let s = liveFor();
    for (let i = 0; i < MAX_LINES + 50; i++) s = progress(s, T, `l${i}`).state;
    expect(s.lines).toHaveLength(MAX_LINES);
    expect(s.lines.at(-1)?.text).toBe(`l${MAX_LINES + 49}`);
  });
});

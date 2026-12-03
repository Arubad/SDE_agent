import { afterEach, describe, expect, it, vi } from "vitest";
import { makeNotifier, telegramNotifier } from "../src/telegram";
import { formatSummary } from "../src/summary";
import { noopNotifier } from "../src/notifier";
import type { State } from "../src/machine";
import type { Env } from "../src/env";

const TOKEN = "123456:SECRET-TOKEN";
const ok = (result: unknown) => new Response(JSON.stringify({ ok: true, result }), { status: 200 });

function mockFetch(impl: (url: string, init: RequestInit) => Promise<Response>) {
  const calls: { url: string; body: any; init: RequestInit }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    calls.push({ url, body: JSON.parse(String(init.body)), init });
    return impl(url, init);
  });
  vi.stubGlobal("fetch", fn);
  return { fn, calls };
}

function captureLogs() {
  const lines: string[] = [];
  const rec = (...a: unknown[]) => { lines.push(a.map((x) => (x instanceof Error ? `${x.name}: ${x.message}` : String(x))).join(" ")); };
  vi.spyOn(console, "error").mockImplementation(rec);
  vi.spyOn(console, "warn").mockImplementation(rec);
  vi.spyOn(console, "log").mockImplementation(rec);
  return lines;
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("telegram client", () => {
  it("no parse_mode sent", async () => {
    const { calls } = mockFetch(async (url) => (url.endsWith("/sendMessage") ? ok({ message_id: 42 }) : ok(true)));
    const n = telegramNotifier(TOKEN, "777");
    expect(await n.send("hello <b>x</b>", { silent: true })).toBe(42);
    await n.edit(42, "edited");
    expect(calls[0].url).toBe(`https://api.telegram.org/bot${TOKEN}/sendMessage`);
    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].body).toEqual({ chat_id: "777", text: "hello <b>x</b>", disable_notification: true });
    expect(calls[1].url).toBe(`https://api.telegram.org/bot${TOKEN}/editMessageText`);
    expect(calls[1].body).toEqual({ chat_id: "777", message_id: 42, text: "edited" });
    for (const c of calls) expect(c.body).not.toHaveProperty("parse_mode");
  });

  it("buzzing send sets disable_notification false", async () => {
    const { calls } = mockFetch(async () => ok({ message_id: 1 }));
    await telegramNotifier(TOKEN, "777").send("buzz", { silent: false });
    expect(calls[0].body.disable_notification).toBe(false);
  });

  it("HTTP errors give null / void and never log the token", async () => {
    const logs = captureLogs();
    mockFetch(async () => new Response(JSON.stringify({ ok: false, description: "bad" }), { status: 500 }));
    const n = telegramNotifier(TOKEN, "777");
    expect(await n.send("x", { silent: false })).toBeNull();
    await expect(n.edit(1, "y")).resolves.toBeUndefined();
    expect(logs.length).toBeGreaterThan(0);
    for (const l of logs) { expect(l).not.toContain("SECRET-TOKEN"); expect(l).not.toContain("api.telegram.org"); }
  });

  it("thrown fetch errors and bad JSON give null and never log the token", async () => {
    const logs = captureLogs();
    mockFetch(async () => { throw new TypeError(`fetch failed for https://api.telegram.org/bot${TOKEN}/sendMessage`); });
    const n = telegramNotifier(TOKEN, "777");
    expect(await n.send("x", { silent: false })).toBeNull();
    await expect(n.edit(1, "y")).resolves.toBeUndefined();
    mockFetch(async () => new Response("not json", { status: 200 }));
    expect(await n.send("x", { silent: false })).toBeNull();
    mockFetch(async () => ok({}));
    expect(await n.send("x", { silent: false })).toBeNull();
    for (const l of logs) expect(l).not.toContain("SECRET-TOKEN");
  });

  it("times out a hung call", async () => {
    captureLogs();
    mockFetch((_url, init) => new Promise((_, reject) => {
      init.signal!.addEventListener("abort", () => reject(init.signal!.reason));
    }));
    const n = telegramNotifier(TOKEN, "777", { timeoutMs: 20 });
    expect(await n.send("x", { silent: false })).toBeNull();
    await expect(n.edit(1, "y")).resolves.toBeUndefined();
  });

  it("uses a 3 s timeout by default", async () => {
    const spy = vi.spyOn(AbortSignal, "timeout");
    mockFetch(async () => ok({ message_id: 1 }));
    await telegramNotifier(TOKEN, "777").send("x", { silent: false });
    expect(spy).toHaveBeenCalledWith(3000);
  });

  it("makeNotifier is a no-op without a token or chat id", () => {
    expect(makeNotifier({ TELEGRAM_BOT_TOKEN: TOKEN } as Env)).toBe(noopNotifier);
    expect(makeNotifier({ TELEGRAM_CHAT_ID: "1" } as Env)).toBe(noopNotifier);
    expect(makeNotifier({ TELEGRAM_BOT_TOKEN: TOKEN, TELEGRAM_CHAT_ID: "1" } as Env)).not.toBe(noopNotifier);
  });
});

const AT = Date.UTC(2026, 11, 3, 10, 5); // 10:05 UTC = 10:05 London in December, 15:35 Kolkata
const state = (lines: { at: number; text: string }[]): State =>
  ({ phase: "live", requestNo: 3, demoNo: 3, requestedAt: AT, lines });

describe("summary", () => {
  it("summary keeps last 40 lines under 4000 chars", () => {
    const lines = Array.from({ length: 60 }, (_, i) => ({ at: AT + i * 60_000, text: `${String(i).padStart(3, "0")} ${"x".repeat(196)}` }));
    const text = formatSummary(state(lines));
    expect(text.length).toBeLessThan(4000);
    expect(text.split("\n")[0]).toBe("Live demo request #3 · 10:05");
    expect(text).toContain("059 xxx");
    expect(text).not.toContain("019 xxx");
    const body = text.split("\n").slice(1);
    expect(body.length).toBeLessThanOrEqual(40);
    expect(body.at(-1)).toMatch(/^11:04  059 x+$/);
  });

  it("shows exactly the last 40 short lines as HH:MM  text", () => {
    const lines = Array.from({ length: 50 }, (_, i) => ({ at: AT + i * 60_000, text: `l${i}` }));
    const body = formatSummary(state(lines)).split("\n").slice(1);
    expect(body).toHaveLength(40);
    expect(body[0]).toBe("10:15  l10");
    expect(body[39]).toBe("10:54  l49");
  });

  it("uses OWNER_TZ when set, Europe/London otherwise or when invalid", () => {
    const s = state([{ at: AT, text: "a" }]);
    expect(formatSummary(s, "Asia/Kolkata")).toBe("Live demo request #3 · 15:35\n15:35  a");
    expect(formatSummary(s)).toBe("Live demo request #3 · 10:05\n10:05  a");
    expect(formatSummary(s, "Not/AZone")).toBe("Live demo request #3 · 10:05\n10:05  a");
    // Summer time in London is UTC+1.
    const summer = Date.UTC(2026, 6, 1, 10, 5);
    expect(formatSummary({ ...s, requestedAt: summer, lines: [] })).toBe("Live demo request #3 · 11:05");
  });

  it("a single huge line is cut to keep the message under 4000", () => {
    const text = formatSummary(state([{ at: AT, text: "y".repeat(5000) }]));
    expect(text.length).toBeLessThan(4000);
    expect(text.startsWith("Live demo request #3 · 10:05\n10:05  yyy")).toBe(true);
  });

  it("falls back to the first line's time for the header (live without a request)", () => {
    const s: State = { phase: "live_waiting", requestNo: 2, demoNo: 3, liveAt: AT, lines: [{ at: AT, text: "demo live" }] };
    expect(formatSummary(s).split("\n")[0]).toBe("Live demo request #2 · 10:05");
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import worker, { Coordinator } from "../src/index";
import { makeNotifier } from "../src/telegram";
import type { Env } from "../src/env";
import type { Notifier } from "../src/notifier";

const ORIGIN = "https://arubad.github.io";
const BASE = "https://roadmap-tutor-demo.owner.workers.dev";
const SECRET = "shared-secret-for-tests";
const IP = "203.0.113.9";
const HEX32 = /^[0-9a-f]{32}$/;

// The DO storage subset the Coordinator uses, including list/delete for the rate-limit counters.
function fakeState() {
  const store = new Map<string, unknown>();
  let chain: Promise<unknown> = Promise.resolve();
  const st = {
    alarm: null as number | null,
    store,
    blockConcurrencyWhile<T>(fn: () => Promise<T>): Promise<T> {
      const p = chain.then(fn);
      chain = p.then(() => undefined, () => undefined);
      return p;
    },
    storage: {
      async get(k: string) { await Promise.resolve(); return structuredClone(store.get(k)); },
      async put(k: string, v: unknown) { await Promise.resolve(); store.set(k, structuredClone(v)); },
      async delete(k: string | string[]) {
        await Promise.resolve();
        // Cloudflare refuses a multi-key delete of more than 128 keys.
        if (Array.isArray(k) && k.length > 128) throw new RangeError(`delete of ${k.length} keys (max 128)`);
        if (Array.isArray(k)) { let n = 0; for (const x of k) if (store.delete(x)) n++; return n; }
        return store.delete(k);
      },
      async list(opts: { prefix?: string } = {}) {
        await Promise.resolve();
        const out = new Map<string, unknown>();
        for (const [k, v] of [...store.entries()].sort(([a], [b]) => (a < b ? -1 : 1))) {
          if (!opts.prefix || k.startsWith(opts.prefix)) out.set(k, structuredClone(v));
        }
        return out;
      },
      async setAlarm(t: number) { st.alarm = t; },
      async getAlarm() { return st.alarm; },
      async deleteAlarm() { st.alarm = null; },
    },
  };
  return st;
}

const utf8 = (s: string) => new TextEncoder().encode(s);
const hexOf = (b: ArrayBuffer) => Array.from(new Uint8Array(b), (x) => x.toString(16).padStart(2, "0")).join("");
const sha256 = async (b: Uint8Array<ArrayBuffer>) => hexOf(await crypto.subtle.digest("SHA-256", b));

// Signs exactly like backend/tutor/demo/worker_client.py `sign()` + `_post()`, reimplemented here rather than
// reusing src/sign.ts: message = f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}" over the exact
// body bytes, hmac.new(secret.encode(), message.encode(), sha256).hexdigest(); ts = int(clock()), path = urlsplit(url).path.
async function pySign(secret: string, ts: number, method: string, path: string, body: Uint8Array<ArrayBuffer>): Promise<string> {
  const message = `${ts}\n${method}\n${path}\n${await sha256(body)}`;
  const key = await crypto.subtle.importKey("raw", utf8(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return hexOf(await crypto.subtle.sign("HMAC", key, utf8(message)));
}

type TgImpl = (url: string, init: RequestInit) => Promise<Response>;
const tgOk: TgImpl = (() => { let id = 500; return async () => new Response(JSON.stringify({ ok: true, result: { message_id: id++ } })); })();

function setup(opts: { secret?: string | null; tg?: TgImpl; makeNotifier?: (env: Env) => Notifier; failOps?: string[] } = {}) {
  const st = fakeState();
  let now = 1_800_000_000_000;
  const names: string[] = [];
  const env = {
    ALLOWED_ORIGIN: ORIGIN,
    TELEGRAM_BOT_TOKEN: "999:TOKEN",
    TELEGRAM_CHAT_ID: "4242",
    ...(opts.secret === null ? {} : { DEMO_SHARED_SECRET: opts.secret ?? SECRET }),
  } as Env;
  const coord = new Coordinator(st as unknown as DurableObjectState, env,
    { now: () => now, ...(opts.makeNotifier ? { makeNotifier: opts.makeNotifier } : {}) });
  env.COORD = {
    idFromName(n: string) { names.push(n); return { name: n }; },
    get() {
      return {
        async fetch(input: RequestInfo | URL, init?: RequestInit) {
          const req = new Request(input, init);
          if (opts.failOps?.includes(((await req.clone().json()) as any).op)) return new Response("boom", { status: 500 });
          return coord.fetch(req);
        },
      };
    },
  } as unknown as DurableObjectNamespace;

  const tgCalls: { url: string; body: any; init: RequestInit }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    if (!url.startsWith("https://api.telegram.org/")) throw new Error(`unexpected network call to ${url}`);
    tgCalls.push({ url, body: JSON.parse(String(init.body)), init });
    return (opts.tg ?? tgOk)(url, init);
  }));

  const raw = (path: string, init: RequestInit = {}) => worker.fetch(new Request(BASE + path, init), env);
  // Replies don't wait for Telegram; settle queued effects before tests look at Telegram calls.
  const call = async (path: string, init: RequestInit = {}) => { const r = await raw(path, init); await coord.settled(); return r; };
  const pub = (path: string, o: { method?: string; body?: string; origin?: string | null; ip?: string; type?: string } = {}) => {
    const headers: Record<string, string> = { "CF-Connecting-IP": o.ip ?? IP };
    if (o.origin !== null) headers.Origin = o.origin ?? ORIGIN;
    if (o.body !== undefined) headers["Content-Type"] = o.type ?? "application/json";
    return call(path, { method: o.method ?? (path.startsWith("/status") ? "GET" : "POST"), body: o.body, headers });
  };
  const signed = async (path: string, body: string, o: { ts?: number; secret?: string; signBody?: string; origin?: string; signPath?: string } = {}) => {
    const ts = o.ts ?? Math.floor(Date.now() / 1000);
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "X-Demo-Timestamp": String(ts),
      "X-Demo-Signature": await pySign(o.secret ?? SECRET, ts, "POST", o.signPath ?? path, utf8(o.signBody ?? body)),
    };
    if (o.origin) headers.Origin = o.origin;
    return call(path, { method: "POST", body, headers });
  };
  const request = async (ip = IP) => {
    const res = await pub("/request", { ip });
    return { res, body: (await res.json()) as Record<string, any> };
  };
  // Back to idle: /offline alone keeps a waiting request (R-P3-20), so go live first.
  const reset = async () => {
    await signed("/live", PY_LIVE);
    return signed("/offline", '{"reason":"owner","spent_usd":0.0,"month_usd":0.0}');
  };
  const stateOf = () => st.store.get("state") as Record<string, any> | undefined;
  // Fires the alarm like a real DO: the schedule is cleared when it fires.
  const fire = async () => { st.alarm = null; await coord.alarm(); await coord.settled(); };
  return { st, env, coord, names, tgCalls, raw, call, pub, signed, request, reset, stateOf, fire, now: () => now,
    advance: (ms: number) => { now += ms; } };
}

// json.dumps(payload, separators=(",", ":")) as worker_client.py sends it: floats keep ".0", non-ASCII is \u-escaped.
const PY_LIVE = '{"url":"https://abc-def.trycloudflare.com/demo/redeem?t=Zm9v","signin_deadline":"2026-12-03T10:10:00.123456+00:00","budget_usd":2.0}';

let logs: string[];
beforeEach(() => {
  logs = [];
  const rec = (...a: unknown[]) => { logs.push(a.map(String).join(" ")); };
  for (const k of ["log", "info", "warn", "error", "debug"] as const) vi.spyOn(console, k).mockImplementation(rec);
});
afterEach(() => {
  for (const l of logs) expect(l).not.toContain("203.0.113"); // never log a client IP
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("routing", () => {
  it("routes to the one coordinator named main", async () => {
    const { names, request } = setup();
    const { res } = await request();
    expect(res.status).toBe(200);
    expect(new Set(names)).toEqual(new Set(["main"]));
  });

  it("unknown paths are 404", async () => {
    const { pub, call } = setup();
    expect((await pub("/nope")).status).toBe(404);
    expect((await call("/")).status).toBe(404);
    expect((await call("/request/extra", { method: "POST", headers: { Origin: ORIGIN } })).status).toBe(404);
  });

  it("wrong method is 405", async () => {
    const { pub, call } = setup();
    expect((await pub("/request", { method: "GET" })).status).toBe(405);
    expect((await pub("/status", { method: "POST" })).status).toBe(405);
    expect((await call("/live", { method: "GET" })).status).toBe(405);
  });
});

describe("signed routes", () => {
  it("accepts a body signed exactly like worker_client.py", async () => {
    const { request, signed, stateOf } = setup();
    await request();
    const res = await signed("/live", PY_LIVE);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
    expect(stateOf()).toMatchObject({
      phase: "live", url: "https://abc-def.trycloudflare.com/demo/redeem?t=Zm9v",
      signinDeadline: "2026-12-03T10:10:00.123Z", budgetUsd: 2, // re-emitted as an ISO time (R-P3-26)
    });
    expect((await signed("/progress", '{"line":"caf\\u00e9 opened lesson 3"}')).status).toBe(200);
    expect(stateOf()!.lines.at(-1).text).toBe("café opened lesson 3");
    expect((await signed("/offline", '{"reason":"time","spent_usd":0.412345,"month_usd":3.5}')).status).toBe(200);
    expect(stateOf()!.phase).toBe("idle");
  });

  it("accepts headers produced by the real worker_client.sign (golden values)", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(1_800_000_010_000); // 10 s after the signed timestamp
    try {
      const { request, call, stateOf } = setup();
      await request();
      const res = await call("/live", { method: "POST", body: PY_LIVE, headers: {
        "Content-Type": "application/json", "X-Demo-Timestamp": "1800000000",
        "X-Demo-Signature": "8b286bd8620c06ffe3f6e4c548108ac0b1d32ff1339efddd1b44437eaf7d4f47",
      } });
      expect(res.status).toBe(200);
      expect(stateOf()!.phase).toBe("live");
    } finally { vi.useRealTimers(); }
  });

  it("signature refusals", async () => {
    const { request, signed, call, stateOf } = setup();
    await request();
    const before = structuredClone(stateOf());
    const now = Math.floor(Date.now() / 1000);
    expect((await signed("/live", PY_LIVE, { ts: now - 120 })).status).toBe(401); // stale
    expect((await signed("/live", PY_LIVE, { ts: now + 120 })).status).toBe(401); // future
    expect((await signed("/live", PY_LIVE, { signBody: PY_LIVE.replace("2.0", "9.0") })).status).toBe(401); // tampered
    expect((await signed("/live", PY_LIVE, { secret: "wrong" })).status).toBe(401);
    expect((await signed("/live", PY_LIVE, { signPath: "/progress" })).status).toBe(401);
    expect((await call("/live", { method: "POST", body: PY_LIVE, headers: { "Content-Type": "application/json" } })).status).toBe(401);
    expect((await call("/live", { method: "POST", body: PY_LIVE, headers: { "X-Demo-Timestamp": `${now}.0`, "X-Demo-Signature": "00" } })).status).toBe(401);
    expect(stateOf()).toEqual(before);
  });

  it("signed route with an Origin header is 403 and sends no CORS headers", async () => {
    const { request, signed, call, stateOf } = setup();
    await request();
    const before = structuredClone(stateOf());
    for (const origin of [ORIGIN, "https://evil.example"]) {
      const res = await signed("/live", PY_LIVE, { origin });
      expect(res.status).toBe(403);
      expect(res.headers.get("Access-Control-Allow-Origin")).toBeNull();
    }
    const pre = await call("/live", { method: "OPTIONS", headers: { Origin: ORIGIN, "Access-Control-Request-Method": "POST" } });
    expect(pre.status).toBe(403);
    expect(pre.headers.get("Access-Control-Allow-Origin")).toBeNull();
    expect(stateOf()).toEqual(before);
  });

  it("missing DEMO_SHARED_SECRET is 503, never accepted unsigned", async () => {
    for (const secret of [null, ""]) {
      const { signed, call, stateOf } = setup({ secret });
      expect((await signed("/live", PY_LIVE)).status).toBe(503); // signed with the client's secret
      expect((await call("/progress", { method: "POST", body: '{"line":"x"}' })).status).toBe(503);
      expect(stateOf()).toBeUndefined();
    }
  });

  it("bad bodies are 400 and leave the state unchanged", async () => {
    const { request, signed, stateOf } = setup();
    await request();
    const before = structuredClone(stateOf());
    const live = (o: Record<string, unknown>) => JSON.stringify({ url: "https://x.trycloudflare.com/a", signin_deadline: "2026-12-03T10:10:00+00:00", budget_usd: 2, ...o });
    const bad = [
      ["/live", live({ url: "http://x.trycloudflare.com/a" })],
      ["/live", live({ url: "javascript:alert(1)" })],
      ["/live", live({ url: "not a url" })],
      ["/live", live({ url: "https://x.example/" + "a".repeat(2048) })],
      ["/live", live({ url: 5 })],
      ["/live", live({ signin_deadline: "tomorrow" })],
      ["/live", live({ signin_deadline: 1700000000 })],
      ["/live", live({ budget_usd: -1 })],
      ["/live", live({ budget_usd: "2" })],
      ["/live", live({ budget_usd: null })],
      ["/live", '{"url":"https://x.trycloudflare.com/a","signin_deadline":"2026-12-03T10:10:00","budget_usd":1e999}'],
      ["/live", "[]"],
      ["/live", "null"],
      ["/live", "{not json"],
      ["/live", ""],
      ["/progress", '{"line":5}'],
      ["/progress", "{}"],
      ["/offline", '{"reason":"bored","spent_usd":0,"month_usd":0}'],
      ["/offline", '{"reason":"owner","spent_usd":-0.01,"month_usd":0}'],
      ["/offline", '{"reason":"owner","spent_usd":0}'],
      ["/offline", '{"reason":"constructor","spent_usd":0,"month_usd":0}'],
    ];
    for (const [path, body] of bad) {
      const res = await signed(path, body);
      expect(res.status, `${path} ${body}`).toBe(400);
    }
    expect(stateOf()).toEqual(before);
  });

  it("signin_deadline is passed on as new Date(value).toISOString() (R-P3-26)", async () => {
    const { request, signed, stateOf, pub } = setup();
    const { body } = await request();
    const res = await signed("/live", JSON.stringify({ url: "https://x.trycloudflare.com/a", signin_deadline: "2026-12-03T15:40:00+05:30", budget_usd: 1 }));
    expect(res.status).toBe(200);
    expect(stateOf()!.signinDeadline).toBe("2026-12-03T10:10:00.000Z");
    expect(await (await pub(`/status?visitor=${body.visitor}`)).json()).toMatchObject({ signinDeadline: "2026-12-03T10:10:00.000Z" });
  });

  it("offline while a visitor waits keeps the request (R-P3-20)", async () => {
    const { request, signed, pub } = setup();
    const { body } = await request();
    expect((await signed("/offline", '{"reason":"error","spent_usd":0.0,"month_usd":0.0}')).status).toBe(200);
    expect(await (await pub(`/status?visitor=${body.visitor}`)).json()).toMatchObject({ status: "requested" });
  });

  it("progress lines are cut to 200 characters", async () => {
    const { request, signed, stateOf } = setup();
    await request();
    expect((await signed("/progress", JSON.stringify({ line: "z".repeat(300) }))).status).toBe(200);
    expect(stateOf()!.lines.at(-1).text).toBe("z".repeat(200));
  });

  it("bodies over 4 KiB are 413", async () => {
    const { signed, pub, call, stateOf } = setup();
    const big = JSON.stringify({ line: "z".repeat(5000) });
    expect((await signed("/progress", big)).status).toBe(413);
    expect((await pub("/lead", { body: JSON.stringify({ email: "a@b.co", note: "n".repeat(5000) }) })).status).toBe(413);
    // No Content-Length (a stream): the actual length is checked.
    const stream = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(big)); c.close(); } });
    const res = await call("/event", { method: "POST", body: stream, duplex: "half", headers: { Origin: ORIGIN, "Content-Type": "text/plain" } } as RequestInit);
    expect(res.status).toBe(413);
    // A claimed Content-Length over the cap is refused before reading.
    const claimed = await call("/lead", { method: "POST", body: "{}", headers: { Origin: ORIGIN, "Content-Length": "99999" } });
    expect(claimed.status).toBe(413);
    expect(stateOf()).toBeUndefined();
  });
});

describe("public routes", () => {
  it("cors only for the portfolio", async () => {
    const { pub, call } = setup();
    const pre = await call("/request", { method: "OPTIONS", headers: { Origin: ORIGIN, "Access-Control-Request-Method": "POST" } });
    expect(pre.status).toBe(204);
    expect(pre.headers.get("Access-Control-Allow-Origin")).toBe("https://arubad.github.io");
    expect(pre.headers.get("Access-Control-Allow-Methods")).toContain("POST");
    expect(pre.headers.get("Access-Control-Allow-Headers")).toBe("Content-Type");
    expect(pre.headers.get("Vary")).toBe("Origin");
    for (const path of ["/status", "/lead", "/event"]) {
      expect((await call(path, { method: "OPTIONS", headers: { Origin: ORIGIN } })).status).toBe(204);
    }
    const evilPre = await call("/request", { method: "OPTIONS", headers: { Origin: "https://evil.example" } });
    expect(evilPre.status).toBe(403);
    expect(evilPre.headers.get("Access-Control-Allow-Origin")).toBeNull();
    for (const origin of ["https://evil.example", "https://arubad.github.io.evil.example", "http://arubad.github.io", "null", null]) {
      const res = await pub("/request", { origin });
      expect(res.status, String(origin)).toBe(403);
      expect(res.headers.get("Access-Control-Allow-Origin")).toBeNull();
      expect((await pub("/status", { origin })).status).toBe(403);
    }
    const ok = await pub("/request");
    expect(ok.status).toBe(200);
    expect(ok.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
    expect(ok.headers.get("Vary")).toBe("Origin");
    const st = await pub("/status");
    expect(st.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
  });

  it("request gives a fresh hex visitor id; status follows the machine", async () => {
    const { request, pub, signed } = setup();
    const a = await request();
    expect(a.body.status).toBe("requested");
    expect(a.body.visitor).toMatch(HEX32);
    const b = await request("198.51.100.7");
    expect(b.body.status).toBe("busy");
    expect(b.body.visitor).toMatch(HEX32);
    expect(b.body.visitor).not.toBe(a.body.visitor);
    expect(await (await pub(`/status?visitor=${a.body.visitor}`)).json()).toMatchObject({ status: "requested", elapsedS: 0 });
    expect(await (await pub("/status")).json()).toEqual({ status: "busy" });
    expect((await pub("/status?visitor=../../x")).status).toBe(400);
    await signed("/live", PY_LIVE);
    const live = await (await pub(`/status?visitor=${a.body.visitor}`)).json() as any;
    expect(live.signinDeadline).toBe("2026-12-03T10:10:00.123Z");
    expect(live).toMatchObject({ status: "live", url: "https://abc-def.trycloudflare.com/demo/redeem?t=Zm9v" });
    expect(await (await pub(`/status?visitor=${b.body.visitor}`)).json()).toEqual({ status: "busy" });
  });

  it("a demo that went live after the request was dropped is open, and a new request joins it (R-P3-19)", async () => {
    const { request, pub, signed, stateOf } = setup();
    const a = await request();
    await pub("/event", { type: "text/plain", body: JSON.stringify({ visitor: a.body.visitor, type: "page_closed" }) });
    expect(stateOf()!.phase).toBe("idle");
    await signed("/live", PY_LIVE);
    expect(await (await pub(`/status?visitor=${a.body.visitor}`)).json()).toEqual({ status: "open" });
    expect(await (await pub("/status")).json()).toEqual({ status: "open" });
    const b = await request();
    expect(b.body).toMatchObject({ status: "live", url: "https://abc-def.trycloudflare.com/demo/redeem?t=Zm9v" });
  });

  it("sendBeacon text/plain event accepted", async () => {
    const { request, pub, stateOf } = setup();
    const { body } = await request();
    const res = await pub("/event", { type: "text/plain;charset=UTF-8", body: JSON.stringify({ visitor: body.visitor, type: "video_started" }) });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
    expect(stateOf()!.lines.at(-1).text).toBe("started the walkthrough video");
    expect((await pub("/event", { body: JSON.stringify({ visitor: body.visitor, type: "video_finished" }) })).status).toBe(200);
    expect(stateOf()!.lines.at(-1).text).toBe("finished the walkthrough video");
    expect((await pub("/event", { body: JSON.stringify({ visitor: body.visitor, type: "nope" }) })).status).toBe(400);
    expect((await pub("/event", { body: JSON.stringify({ visitor: "x", type: "video_started" }) })).status).toBe(400);
    expect((await pub("/event", { body: "not json", type: "text/plain" })).status).toBe(400);
    expect((await pub("/event", { body: JSON.stringify({ visitor: body.visitor, type: "video_started" }), type: "application/x-www-form-urlencoded" })).status).toBe(415);
  });

  it("lead validation", async () => {
    const { pub, tgCalls, st } = setup();
    const lead = (b: unknown, ip?: string) => pub("/lead", { body: typeof b === "string" ? b : JSON.stringify(b), ip });
    const r = await lead({ email: "recruiter@company.co.uk", note: "Loved the video" });
    expect(r.status).toBe(200);
    expect(await r.json()).toEqual({ ok: true });
    expect(tgCalls.at(-1)!.body).toMatchObject({ text: "Email from demo visitor: recruiter@company.co.uk\nLoved the video", disable_notification: false });
    expect((await lead({ email: "x@y.io" }, "198.51.100.1")).status).toBe(200);
    expect(tgCalls.at(-1)!.body.text).toBe("Email from demo visitor: x@y.io");
    const n = tgCalls.length;
    const bad = [
      { email: "no-at-sign.com" }, { email: "a@b@c.com" }, { email: "a@nodot" }, { email: "a.b@c" }, { email: "@b.co" },
      { email: "a@b.co\nInjected line" }, { email: "a b@c.co" }, { email: `${"a".repeat(250)}@b.co` }, { email: 5 }, {},
      { email: "a@b.co", note: "n".repeat(501) }, { email: "a@b.co", note: 7 }, "[]", "not json",
    ];
    for (const b of bad) expect((await lead(b, "198.51.100.2")).status, JSON.stringify(b)).toBe(400);
    expect(tgCalls.length).toBe(n);
    expect(JSON.stringify([...st.store.entries()])).not.toContain("recruiter@company.co.uk");
  });

  it("lead answers 502 when Telegram does not take it", async () => {
    const { pub } = setup({ tg: async () => new Response("{}", { status: 500 }) });
    const r = await pub("/lead", { body: JSON.stringify({ email: "a@b.co" }) });
    expect(r.status).toBe(502);
    expect(r.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
  });
});

describe("rate limits", () => {
  it("rate limits: the 6th request from one IP in an hour is 429 with no Telegram call", async () => {
    const { request, reset, tgCalls } = setup();
    for (let i = 0; i < 5; i++) {
      const { res, body } = await request();
      expect(res.status).toBe(200);
      expect(body.status).toBe("requested");
      await reset();
    }
    const n = tgCalls.length;
    const { res } = await request();
    expect(res.status).toBe(429);
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
    expect(tgCalls.length).toBe(n);
    expect((await request("198.51.100.7")).body.status).toBe("requested"); // another IP is unaffected
  });

  it("the 4th lead from one IP in an hour is 429 with no Telegram call", async () => {
    const { pub, tgCalls } = setup();
    for (let i = 0; i < 3; i++) expect((await pub("/lead", { body: '{"email":"a@b.co"}' })).status).toBe(200);
    const n = tgCalls.length;
    expect((await pub("/lead", { body: '{"email":"a@b.co"}' })).status).toBe(429);
    expect(tgCalls.length).toBe(n);
  });

  it("the 61st event for one visitor in an hour is 429", async () => {
    const { request, pub } = setup();
    const { body } = await request();
    const ev = () => pub("/event", { body: JSON.stringify({ visitor: body.visitor, type: "banner_clicked" }), type: "text/plain" });
    for (let i = 0; i < 60; i++) expect((await ev()).status).toBe(200);
    expect((await ev()).status).toBe(429);
  });

  it("counters are salted hashes, pruned after an hour, and the window reopens", async () => {
    const { request, reset, st, advance } = setup();
    for (let i = 0; i < 5; i++) { await request(); await reset(); }
    expect((await request()).res.status).toBe(429);
    const limitKeys = () => [...st.store.keys()].filter((k) => k.startsWith("limit:"));
    expect(limitKeys()).toHaveLength(2); // IP's counter and the global /request counter
    const dump = () => JSON.stringify([...st.store.entries()]);
    expect(dump()).not.toContain(IP);
    // The key is not an unsalted hash of the IP either.
    const plain = await sha256(utf8(IP));
    expect(dump()).not.toContain(plain);
    const salt = st.store.get("limit-salt");
    expect(typeof salt).toBe("string");

    advance(30 * 60_000);
    await request("198.51.100.7");
    await reset();
    expect(limitKeys()).toHaveLength(3);
    advance(30 * 60_000 + 1000); // IP's window (and the global one) started > 1 h ago
    await request("192.0.2.55");
    await reset();
    expect(limitKeys()).toHaveLength(3); // IP's and the old global counter pruned; 198.51.100.7, 192.0.2.55, a new global
    advance(31 * 60_000);
    await request("192.0.2.56");
    await reset();
    expect(limitKeys()).toHaveLength(3); // 198.51.100.7 pruned
    expect(st.store.get("limit-salt")).toBe(salt);
    expect((await request()).res.status).toBe(200); // a new hour for IP
  });

  it("the coordinator refuses bad limit args", async () => {
    const { env } = setup();
    const stub = env.COORD.get(env.COORD.idFromName("main"));
    for (const args of [{}, { key: "", max: 1, windowS: 60 }, { key: "k", max: 0, windowS: 60 }, { key: "k", max: 1, windowS: 0 },
      { key: "k", max: 1.5, windowS: 60 }, { key: "k", max: 1, windowS: 7200 }, { key: 5, max: 1, windowS: 60 }]) {
      const res = await stub.fetch("https://coord/", { method: "POST", body: JSON.stringify({ op: "limit", args }) });
      expect(res.status, JSON.stringify(args)).toBe(400);
    }
  });
});

describe("fix round 1: limits privacy and cost", () => {
  const limitKeys = (st: ReturnType<typeof fakeState>) => [...st.store.keys()].filter((k) => k.startsWith("limit"));

  it("I1/M6: a limited call leaves nothing behind after an hour, with no further calls", async () => {
    const { request, reset, st, advance, fire, now } = setup();
    const t0 = now();
    await request();
    await reset(); // idle: the machine's alarm is deleted, the limit alarm takes over
    expect(limitKeys(st).length).toBeGreaterThan(0);
    expect(st.alarm).toBe(t0 + 3600_000);
    advance(3600_000);
    await fire();
    expect(limitKeys(st)).toEqual([]); // counters, salt and prune marker all gone
    expect(st.alarm).toBeNull();
  });

  it("I1: the alarm follows the earliest counter and re-arms for the rest", async () => {
    const { pub, st, advance, fire, now } = setup();
    const t0 = now();
    await pub("/lead", { body: '{"email":"a@b.co"}' });
    advance(20 * 60_000);
    await pub("/lead", { body: '{"email":"a@b.co"}', ip: "198.51.100.7" });
    expect(st.alarm).toBe(t0 + 3600_000);
    advance(40 * 60_000);
    await fire();
    expect(st.alarm).toBe(t0 + 80 * 60_000); // the 198.51.100.7 counter (and lead:all) remain
    advance(20 * 60_000);
    await fire();
    expect(limitKeys(st)).toEqual([]);
    expect(st.alarm).toBeNull();
  });

  it("I1: a limit alarm never replaces the machine's 60 s tick; abandonment still fires at 2-3 min", async () => {
    const { pub, request, st, advance, fire, now, stateOf, tgCalls } = setup();
    await pub("/lead", { body: '{"email":"a@b.co"}' }); // idle, alarm at +1 h for the counter
    const t0 = now();
    expect(st.alarm).toBe(t0 + 3600_000);
    await request("198.51.100.7");
    expect(st.alarm).toBeLessThanOrEqual(now() + 60_000);
    let t = 0;
    while (stateOf()!.phase !== "idle" && t < 4 * 60_000) {
      advance(10_000); t += 10_000;
      if (st.alarm !== null && now() >= st.alarm) await fire();
      expect(st.alarm).not.toBeNull();
      if (stateOf()!.phase !== "idle") expect(st.alarm!).toBeLessThanOrEqual(now() + 60_000);
    }
    expect(stateOf()!.phase).toBe("idle");
    expect(t).toBeGreaterThanOrEqual(2 * 60_000);
    expect(t).toBeLessThanOrEqual(3 * 60_000);
    expect(tgCalls.some((c) => c.body.text === "Visitor left before the demo (#1)")).toBe(true);
    expect(st.alarm).toBe(t0 + 3600_000); // back to the earliest counter's expiry
  });

  it("I2: events with made-up visitor ids create no counters", async () => {
    const { request, pub, st } = setup();
    await request();
    const before = limitKeys(st).sort();
    for (let i = 0; i < 30; i++) {
      const visitor = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
      const res = await pub("/event", { body: JSON.stringify({ visitor, type: "video_started" }), type: "text/plain" });
      expect(res.status).toBe(200);
    }
    expect(limitKeys(st).sort()).toEqual(before);
  });

  it("I2: pruning lists the counters at most once a minute", async () => {
    const { request, st, advance } = setup();
    let lists = 0;
    const orig = st.storage.list;
    st.storage.list = async (o) => { lists++; return orig(o); };
    for (let i = 0; i < 10; i++) { await request(`198.51.100.${i}`); advance(1000); }
    expect(lists).toBeLessThanOrEqual(2);
    advance(60_000);
    await request("192.0.2.1");
    expect(lists).toBeLessThanOrEqual(3);
  });

  it("I3: IPv6 clients are limited by their /64", async () => {
    const { request, reset } = setup();
    for (let i = 1; i <= 5; i++) {
      expect((await request(`2001:db8:1:2::${i}`)).res.status).toBe(200);
      await reset();
    }
    expect((await request("2001:0db8:0001:0002:ffff:ffff:ffff:ffff")).res.status).toBe(429);
    expect((await request("2001:db8:1:3::1")).res.status).toBe(200);
  });

  it("I3: IPv4-mapped IPv6 shares the IPv4 address's counter", async () => {
    const { request, reset } = setup();
    for (let i = 0; i < 5; i++) { await request(i % 2 ? "::ffff:198.51.100.9" : "198.51.100.9"); await reset(); }
    expect((await request("::ffff:198.51.100.9")).res.status).toBe(429);
  });

  it("R-P3-22: /request has a ceiling of 20 new requests an hour across all clients; busy replies don't count", async () => {
    const { request, reset, tgCalls } = setup();
    for (let i = 0; i < 20; i++) {
      const { res, body } = await request(`198.51.100.${i}`);
      expect(res.status).toBe(200);
      expect(body.status).toBe("requested");
      if (i < 3) expect((await request(`192.0.2.${i}`)).body.status).toBe("busy"); // not counted
      await reset();
    }
    const n = tgCalls.length;
    const { res, body } = await request("203.0.113.200");
    expect(res.status).toBe(429);
    expect(body).toEqual({ error: "too many requests" });
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
    expect(tgCalls.length).toBe(n);
  });

  it("R-P3-12: /lead has a ceiling of 20 an hour across all clients", async () => {
    const { pub, tgCalls } = setup();
    for (let i = 0; i < 20; i++) expect((await pub("/lead", { body: '{"email":"a@b.co"}', ip: `198.51.100.${i}` })).status).toBe(200);
    const n = tgCalls.length;
    expect((await pub("/lead", { body: '{"email":"a@b.co"}', ip: "192.0.2.77" })).status).toBe(429);
    expect(tgCalls.length).toBe(n);
  });

  it("M6: the next active hour gets a fresh salt", async () => {
    const { request, reset, st, advance, fire } = setup();
    await request();
    await reset();
    const salt = st.store.get("limit-salt");
    advance(3600_000);
    await fire();
    expect(st.store.has("limit-salt")).toBe(false);
    await request();
    expect(st.store.get("limit-salt")).not.toBe(salt);
  });

  it("M1: with Telegram hung, /request answers without waiting for the timeout", async () => {
    const hang: TgImpl = (_url, init) => new Promise((_, reject) => {
      init.signal!.addEventListener("abort", () => reject(init.signal!.reason));
    });
    const { raw, coord, stateOf } = setup({ tg: hang, makeNotifier: (env) => makeNotifier(env, { timeoutMs: 400 }) });
    const t = performance.now();
    const res = await raw("/request", { method: "POST", headers: { Origin: ORIGIN, "CF-Connecting-IP": IP } });
    const took = performance.now() - t;
    expect(res.status).toBe(200);
    expect(((await res.json()) as any).status).toBe("requested");
    expect(took).toBeLessThan(200);
    expect(stateOf()!.phase).toBe("requested");
    await coord.settled();
  });

  it("M3: a failing limiter or coordinator answers JSON with the CORS headers", async () => {
    for (const [op, path] of [["limit", "/request"], ["request", "/request"], ["status", "/status"], ["limit", "/lead"]]) {
      const { pub } = setup({ failOps: [op] });
      const res = await pub(path, path === "/lead" ? { body: '{"email":"a@b.co"}' } : {});
      expect(res.status, `${op} ${path}`).toBe(500);
      expect(res.headers.get("Access-Control-Allow-Origin")).toBe(ORIGIN);
      expect(((await res.json()) as any).error).toEqual(expect.any(String));
    }
  });
});

describe("telegram from the worker", () => {
  it("the default notifier sends through Telegram (plain text) on a request", async () => {
    const { request, tgCalls } = setup();
    await request();
    expect(tgCalls.map((c) => c.url)).toEqual([
      "https://api.telegram.org/bot999:TOKEN/sendMessage",
      "https://api.telegram.org/bot999:TOKEN/sendMessage",
    ]);
    expect(tgCalls[0].body).toEqual({ chat_id: "4242", text: "Live demo request #1", disable_notification: false });
    expect(tgCalls[1].body.disable_notification).toBe(true);
    expect(tgCalls[1].body.text).toMatch(/^Live demo request #1 · \d\d:\d\d\n\d\d:\d\d  requested: run \.\/demo up within 10 min$/);
    for (const c of tgCalls) expect(c.body).not.toHaveProperty("parse_mode");
    for (const c of tgCalls) expect(JSON.stringify(c.body)).not.toContain(IP);
  });

  it("telegram failure does not break request", async () => {
    const { request, stateOf } = setup({ tg: async () => new Response('{"ok":false}', { status: 500 }) });
    const { res, body } = await request();
    expect(res.status).toBe(200);
    expect(body.status).toBe("requested");
    expect(stateOf()!.phase).toBe("requested");
  });

  it("a hung Telegram call times out and request still answers", async () => {
    const hang: TgImpl = (_url, init) => new Promise((_, reject) => {
      init.signal!.addEventListener("abort", () => reject(init.signal!.reason));
    });
    const { request, tgCalls } = setup({ tg: hang, makeNotifier: (env) => makeNotifier(env, { timeoutMs: 30 }) });
    const { res, body } = await request();
    expect(res.status).toBe(200);
    expect(body.status).toBe("requested");
    expect(tgCalls.length).toBeGreaterThan(0);
    for (const c of tgCalls) expect(c.init.signal).toBeInstanceOf(AbortSignal);
  });
});

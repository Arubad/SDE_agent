import type { Env } from "./env";
import { EVENT_TEXT } from "./machine";
import { verify, type Bytes } from "./sign";
import { makeNotifier } from "./telegram";
import { ipBucket, LIMITS } from "./limits";

// The Worker's HTTP layer. Public routes serve the portfolio waiting page (one allowed Origin, CORS);
// signed routes serve the owner's laptop (HMAC, no Origin, no CORS). Everything goes to the one Coordinator.
// Privacy: the client IP (CF-Connecting-IP, IPv6 cut to its /64) is only passed to the rate limiter, which stores a salted hash;
// no request headers are logged and nothing IP/UA-derived reaches Telegram.

export const MAX_BODY = 4096;
const HOUR_S = 3600;
const PUBLIC: Record<string, string> = { "/request": "POST", "/status": "GET", "/lead": "POST", "/event": "POST" };
const SIGNED = new Set(["/live", "/progress", "/offline"]);
const REASONS = new Set(["time", "budget", "owner", "no_signin", "error"]);
const VISITOR = /^[0-9a-f]{32}$/;
const EMAIL = /^[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+\.[^@\s\x00-\x1f\x7f]+$/;
const ISO_START = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;
const MAX_URL = 2048;
const MAX_LINE = 200;
const MAX_EMAIL = 254;
const MAX_NOTE = 500;

type Headers_ = Record<string, string>;
type Json = Record<string, any>;

class HttpError extends Error {
  constructor(readonly status: number, readonly error: string) { super(error); }
}

const json = (body: unknown, status = 200, headers: Headers_ = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

export async function handle(request: Request, env: Env): Promise<Response> {
  const path = new URL(request.url).pathname;
  try {
    if (Object.hasOwn(PUBLIC, path)) return await publicRoute(request, env, path);
    if (SIGNED.has(path)) return await signedRoute(request, env, path);
    return json({ error: "not found" }, 404);
  } catch (e) {
    console.error(`worker error on ${path}: ${e instanceof Error ? e.name : typeof e}`);
    return json({ error: "internal error" }, 500);
  }
}

// ---- public routes (the portfolio page) ----

async function publicRoute(req: Request, env: Env, path: string): Promise<Response> {
  if (!env.ALLOWED_ORIGIN || req.headers.get("Origin") !== env.ALLOWED_ORIGIN) return json({ error: "forbidden" }, 403);
  const cors: Headers_ = { "Access-Control-Allow-Origin": env.ALLOWED_ORIGIN, Vary: "Origin" };
  const method = PUBLIC[path];
  if (req.method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: { ...cors, "Access-Control-Allow-Methods": `${method}, OPTIONS`, "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "86400" },
    });
  }
  if (req.method !== method) return json({ error: "method not allowed" }, 405, { ...cors, Allow: `${method}, OPTIONS` });
  try {
    const [body, status] = await PUBLIC_HANDLERS[path](req, env);
    return json(body, status, cors);
  } catch (e) {
    if (e instanceof HttpError) return json({ error: e.error }, e.status, cors);
    // Still readable by the page: an error with the CORS headers, never a bare 500.
    console.error(`worker error on ${path}: ${e instanceof Error ? e.name : typeof e}`);
    return json({ error: "internal error" }, 500, cors);
  }
}

type Handler = (req: Request, env: Env) => Promise<[Json, number]>;

const client = (req: Request) => ipBucket(req.headers.get("CF-Connecting-IP") ?? "unknown");

const PUBLIC_HANDLERS: Record<string, Handler> = {
  async "/request"(req, env) {
    await readBody(req);
    if (!(await allowed(env, `request:${client(req)}`, LIMITS.requestPerIp))) throw new HttpError(429, "too many requests");
    const visitor = randomHex(16);
    const r = await coord(env, "request", { visitor });
    return r.status === 200 ? [{ visitor, ...r.body }, 200] : [r.body, r.status];
  },

  async "/status"(req, env) {
    const v = new URL(req.url).searchParams.get("visitor");
    if (v !== null && !VISITOR.test(v)) throw new HttpError(400, "bad visitor");
    const r = await coord(env, "status", v === null ? {} : { visitor: v });
    return [r.body, r.status];
  },

  async "/event"(req, env) {
    const type = (req.headers.get("Content-Type") ?? "").split(";")[0].trim().toLowerCase();
    if (type !== "application/json" && type !== "text/plain") throw new HttpError(415, "unsupported content type");
    const b = parseObject(await readBody(req));
    if (typeof b.visitor !== "string" || !VISITOR.test(b.visitor)) throw new HttpError(400, "bad visitor");
    if (typeof b.type !== "string" || !Object.hasOwn(EVENT_TEXT, b.type)) throw new HttpError(400, "bad event type");
    // Rate-limited inside the coordinator, and only for the current visitor (made-up ids create no counters).
    const r = await coord(env, "event", { visitor: b.visitor, type: b.type });
    return [r.body, r.status];
  },

  async "/lead"(req, env) {
    const b = parseObject(await readBody(req));
    const { email } = b;
    const note = b.note ?? "";
    if (typeof email !== "string" || email.length > MAX_EMAIL || !EMAIL.test(email)) throw new HttpError(400, "bad email");
    if (typeof note !== "string" || note.length > MAX_NOTE) throw new HttpError(400, "bad note");
    if (!(await allowed(env, `lead:${client(req)}`, LIMITS.leadPerIp))) throw new HttpError(429, "too many requests");
    if (!(await allowed(env, "lead:all", LIMITS.leadGlobal))) throw new HttpError(429, "too many requests");
    // The email goes to Telegram only; it is never stored.
    const sent = await makeNotifier(env).send(`Email from demo visitor: ${email}` + (note ? `\n${note}` : ""), { silent: false });
    return sent === null ? [{ ok: false, error: "not delivered" }, 502] : [{ ok: true }, 200];
  },
};

// ---- signed routes (the owner's laptop) ----

async function signedRoute(req: Request, env: Env, path: string): Promise<Response> {
  if (req.headers.has("Origin")) return json({ error: "forbidden" }, 403); // never called from a browser
  if (req.method !== "POST") return json({ error: "method not allowed" }, 405, { Allow: "POST" });
  const secret = env.DEMO_SHARED_SECRET;
  if (!secret) return json({ error: "signing not configured" }, 503);
  try {
    const bytes = await readBody(req);
    const ts = req.headers.get("X-Demo-Timestamp") ?? "";
    const sig = req.headers.get("X-Demo-Signature") ?? "";
    if (!(await verify(secret, ts, req.method, path, bytes, sig, Math.floor(Date.now() / 1000)))) {
      return json({ error: "unauthorized" }, 401);
    }
    const args = SIGNED_BODIES[path](parseObject(bytes));
    if (!args) return json({ error: "bad body" }, 400);
    const r = await coord(env, path.slice(1), args);
    return json(r.body, r.status);
  } catch (e) {
    if (e instanceof HttpError) return json({ error: e.error }, e.status);
    throw e;
  }
}

const finiteNonNeg = (x: unknown): x is number => typeof x === "number" && Number.isFinite(x) && x >= 0;

const SIGNED_BODIES: Record<string, (b: Json) => Json | null> = {
  "/live"(b) {
    const { url, signin_deadline: deadline, budget_usd: budget } = b;
    if (typeof url !== "string" || url.length > MAX_URL) return null;
    let u: URL;
    try { u = new URL(url); } catch { return null; }
    if (u.protocol !== "https:") return null;
    if (typeof deadline !== "string" || deadline.length > 64 || !ISO_START.test(deadline) || !Number.isFinite(Date.parse(deadline))) return null;
    if (!finiteNonNeg(budget)) return null;
    // One spelling for the page and the summary, whatever offset or precision the laptop sent (R-P3-26).
    return { url, signinDeadline: new Date(deadline).toISOString(), budgetUsd: budget };
  },
  "/progress"(b) {
    if (typeof b.line !== "string") return null;
    // One summary line per entry: line breaks become spaces.
    return { line: b.line.replace(/[\r\n]+/g, " ").slice(0, MAX_LINE) };
  },
  "/offline"(b) {
    const { reason, spent_usd: spent, month_usd: month } = b;
    if (typeof reason !== "string" || !REASONS.has(reason) || !finiteNonNeg(spent) || !finiteNonNeg(month)) return null;
    return { reason, spentUsd: spent, monthUsd: month };
  },
};

// ---- helpers ----

/** Reads the body once, refusing (413) anything over 4 KiB by Content-Length or by the bytes actually sent. */
async function readBody(req: Request): Promise<Bytes> {
  const declared = req.headers.get("Content-Length");
  if (declared !== null && !(Number(declared) <= MAX_BODY)) throw new HttpError(413, "body too large");
  if (!req.body) return new Uint8Array(0);
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_BODY) {
      await reader.cancel().catch(() => {});
      throw new HttpError(413, "body too large");
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const c of chunks) { out.set(c, at); at += c.byteLength; }
  return out;
}

function parseObject(bytes: Bytes): Json {
  let b: unknown;
  try { b = JSON.parse(new TextDecoder().decode(bytes)); } catch { throw new HttpError(400, "bad json"); }
  if (typeof b !== "object" || b === null || Array.isArray(b)) throw new HttpError(400, "bad body");
  return b as Json;
}

function randomHex(n: number): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(n)), (x) => x.toString(16).padStart(2, "0")).join("");
}

async function coord(env: Env, op: string, args: Json): Promise<{ status: number; body: Json }> {
  const stub = env.COORD.get(env.COORD.idFromName("main"));
  const res = await stub.fetch("https://coordinator/", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ op, args }),
  });
  return { status: res.status, body: (await res.json()) as Json };
}

async function allowed(env: Env, key: string, max: number): Promise<boolean> {
  const r = await coord(env, "limit", { key, max, windowS: HOUR_S });
  if (r.status !== 200) throw new HttpError(500, "rate limiter failed");
  return r.body.allowed === true;
}

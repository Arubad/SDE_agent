import { sha256Hex } from "./sign";

// Fixed-window rate limits kept in the Coordinator's storage. A counter's key is sha256(salt + key), where the
// salt is random and generated once per active period. Counters whose window started an hour or more ago are
// pruned: by allow() at most once a minute, and by the Coordinator's alarm, which is always armed for the
// earliest counter's expiry. When none are left the salt goes too, so no IP-derived data outlives the hour.

export const PREFIX = "limit:";
export const SALT_KEY = "limit-salt";
export const PRUNED_AT_KEY = "limit-pruned-at";
export const MAX_WINDOW_S = 3600;
export const PRUNE_EVERY_S = 60;
export const DELETE_MAX = 128; // Cloudflare's cap on keys per storage.delete call

// Per hour: /request and /lead per client (IPv4 address or IPv6 /64), /lead overall, new demo requests overall
// (counted only when a request starts or joins a demo), /event per current visitor.
export const LIMITS = { requestPerIp: 5, requestGlobal: 20, leadPerIp: 3, leadGlobal: 20, eventPerVisitor: 60 } as const;

type Counter = { count: number; windowStart: number };
export type LimitStorage = Pick<DurableObjectStorage, "get" | "put" | "delete" | "list">;

async function salt(storage: LimitStorage): Promise<string> {
  const have = await storage.get<string>(SALT_KEY);
  if (typeof have === "string" && have) return have;
  const fresh = Array.from(crypto.getRandomValues(new Uint8Array(32)), (b) => b.toString(16).padStart(2, "0")).join("");
  await storage.put(SALT_KEY, fresh);
  return fresh;
}

/** Deletes counters whose window started an hour or more ago (and the salt when none are left).
 *  Returns when the earliest remaining counter expires (unix seconds), or null if none remain. */
export async function prune(storage: LimitStorage, nowS: number): Promise<number | null> {
  const all = await storage.list<Counter>({ prefix: PREFIX });
  const old: string[] = [];
  let earliest: number | null = null;
  for (const [k, c] of all) {
    if (!(nowS - c?.windowStart < MAX_WINDOW_S)) old.push(k);
    else earliest = Math.min(earliest ?? Infinity, c.windowStart + MAX_WINDOW_S);
  }
  for (let i = 0; i < old.length; i += DELETE_MAX) await storage.delete(old.slice(i, i + DELETE_MAX));
  if (earliest === null) await storage.delete([SALT_KEY, PRUNED_AT_KEY]);
  else await storage.put(PRUNED_AT_KEY, nowS);
  return earliest;
}

/** Counts one call for `key`. `allowed` is false once `max` calls fell in the current window (not counted then).
 *  `expiresAtS` is when this key's counter is due for pruning. Callers must serialise calls. */
export async function touch(storage: LimitStorage, key: string, max: number, windowS: number, nowS: number):
  Promise<{ allowed: boolean; expiresAtS: number }> {
  const last = await storage.get<number>(PRUNED_AT_KEY);
  if (typeof last !== "number" || nowS - last >= PRUNE_EVERY_S || nowS < last) {
    // Housekeeping only: a failure must not refuse the call or throw out of the caller's lock (R-P3-21).
    try { await prune(storage, nowS); } catch (e) { console.error(`limit prune failed: ${e instanceof Error ? e.name : typeof e}`); }
  }
  const k = PREFIX + (await sha256Hex((await salt(storage)) + key));
  const c = await storage.get<Counter>(k);
  if (c && nowS - c.windowStart < windowS && nowS - c.windowStart < MAX_WINDOW_S) {
    const expiresAtS = c.windowStart + MAX_WINDOW_S;
    if (c.count >= max) return { allowed: false, expiresAtS };
    await storage.put(k, { count: c.count + 1, windowStart: c.windowStart });
    return { allowed: true, expiresAtS };
  }
  await storage.put(k, { count: 1, windowStart: nowS });
  return { allowed: true, expiresAtS: nowS + MAX_WINDOW_S };
}

/** True when `key` has had fewer than `max` allowed calls in the current window (and counts this one). */
export async function allow(storage: LimitStorage, key: string, max: number, windowS: number, nowS: number): Promise<boolean> {
  return (await touch(storage, key, max, windowS, nowS)).allowed;
}

/** The rate-limit bucket for a client address: an IPv4 address as is, IPv6 by its /64 (an IPv4-mapped IPv6
 *  address counts as the IPv4 address). Anything unparseable is used as given, lower-cased. */
export function ipBucket(raw: string): string {
  let ip = raw.trim().toLowerCase();
  if (!ip.includes(":")) return ip;
  ip = ip.replace(/^\[|\]$/g, "").split("%")[0];
  const v4tail = ip.match(/^(.*:)(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4tail) {
    const q = v4tail.slice(2).map(Number);
    if (q.some((x) => x > 255)) return ip;
    ip = `${v4tail[1]}${((q[0] << 8) | q[1]).toString(16)}:${((q[2] << 8) | q[3]).toString(16)}`;
  }
  const halves = ip.split("::");
  if (halves.length > 2) return ip;
  const head = halves[0] ? halves[0].split(":") : [];
  const tail = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  let groups = head;
  if (halves.length === 2) {
    const fill = 8 - head.length - tail.length;
    if (fill < 1) return ip;
    groups = [...head, ...Array<string>(fill).fill("0"), ...tail];
  }
  if (groups.length !== 8 || !groups.every((g) => /^[0-9a-f]{1,4}$/.test(g))) return ip;
  const n = groups.map((g) => parseInt(g, 16));
  if (n.slice(0, 5).every((x) => x === 0) && n[5] === 0xffff) {
    return `${n[6] >> 8}.${n[6] & 255}.${n[7] >> 8}.${n[7] & 255}`;
  }
  return `${n.slice(0, 4).map((x) => x.toString(16)).join(":")}::/64`;
}

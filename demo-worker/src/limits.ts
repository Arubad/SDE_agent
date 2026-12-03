import { sha256Hex } from "./sign";

// Fixed-window rate limits kept in the Coordinator's storage. A counter's key is sha256(salt + key), where the
// salt is random and generated once, so stored keys can't be matched to an IP without the salt. Every call
// prunes counters whose window started an hour or more ago: no IP-derived key outlives the hour.

export const PREFIX = "limit:";
export const SALT_KEY = "limit-salt";
export const MAX_WINDOW_S = 3600;

type Counter = { count: number; windowStart: number };
export type LimitStorage = Pick<DurableObjectStorage, "get" | "put" | "delete" | "list">;

async function salt(storage: LimitStorage): Promise<string> {
  const have = await storage.get<string>(SALT_KEY);
  if (typeof have === "string" && have) return have;
  const fresh = Array.from(crypto.getRandomValues(new Uint8Array(32)), (b) => b.toString(16).padStart(2, "0")).join("");
  await storage.put(SALT_KEY, fresh);
  return fresh;
}

async function prune(storage: LimitStorage, nowS: number): Promise<void> {
  const all = await storage.list<Counter>({ prefix: PREFIX });
  const old = [...all].filter(([, c]) => !(nowS - c?.windowStart < MAX_WINDOW_S)).map(([k]) => k);
  if (old.length) await storage.delete(old);
}

/** True when `key` has had fewer than `max` allowed calls in the current window (and counts this one).
 *  Callers must serialise calls (the Coordinator runs it inside blockConcurrencyWhile). */
export async function allow(storage: LimitStorage, key: string, max: number, windowS: number, nowS: number): Promise<boolean> {
  await prune(storage, nowS);
  const k = PREFIX + (await sha256Hex((await salt(storage)) + key));
  const c = await storage.get<Counter>(k);
  if (c && nowS - c.windowStart < windowS) {
    if (c.count >= max) return false;
    await storage.put(k, { count: c.count + 1, windowStart: c.windowStart });
    return true;
  }
  await storage.put(k, { count: 1, windowStart: nowS });
  return true;
}

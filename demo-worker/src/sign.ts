// Request signing shared with backend/tutor/demo/worker_client.py:
// hex(HMAC-SHA256(secret, `${ts}\n${method}\n${path}\n${sha256hex(body)}`)), timestamps within 60 s.

export const MAX_SKEW_S = 60;
const enc = new TextEncoder();
export type Bytes = Uint8Array<ArrayBuffer>;

const hex = (buf: ArrayBuffer): string =>
  Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");

const bytes = (x: string | Bytes): Bytes => (typeof x === "string" ? enc.encode(x) : x);

export async function sha256Hex(data: string | Bytes): Promise<string> {
  return hex(await crypto.subtle.digest("SHA-256", bytes(data)));
}

export async function sign(secret: string, ts: number | string, method: string, path: string, body: string | Bytes): Promise<string> {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const message = `${ts}\n${method}\n${path}\n${await sha256Hex(body)}`;
  return hex(await crypto.subtle.sign("HMAC", key, enc.encode(message)));
}

// Equal-length strings compared without an early exit; lengths are public (always 64 for a valid signature).
export function constantTimeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/** `ts` is the X-Demo-Timestamp header as received: it must be a plain integer string. */
export async function verify(
  secret: string, ts: string, method: string, path: string, body: string | Bytes, signature: string, nowS: number,
): Promise<boolean> {
  if (!secret || !/^\d{1,12}$/.test(ts) || !/^[0-9a-f]{64}$/.test(signature)) return false;
  if (Math.abs(nowS - Number(ts)) > MAX_SKEW_S) return false;
  // The timestamp is signed as the exact header text, like every other part of the request.
  return constantTimeEqual(await sign(secret, ts, method, path, body), signature);
}

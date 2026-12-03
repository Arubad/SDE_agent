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

const hmacKey = (secret: string, usage: "sign" | "verify") =>
  crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [usage]);

const message = async (ts: number | string, method: string, path: string, body: string | Bytes) =>
  enc.encode(`${ts}\n${method}\n${path}\n${await sha256Hex(body)}`);

export async function sign(secret: string, ts: number | string, method: string, path: string, body: string | Bytes): Promise<string> {
  return hex(await crypto.subtle.sign("HMAC", await hmacKey(secret, "sign"), await message(ts, method, path, body)));
}

const fromHex = (h: string): Bytes => {
  const out = new Uint8Array(h.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(h.slice(2 * i, 2 * i + 2), 16);
  return out;
};

/** `ts` is the X-Demo-Timestamp header as received: it must be a plain integer string. */
export async function verify(
  secret: string, ts: string, method: string, path: string, body: string | Bytes, signature: string, nowS: number,
): Promise<boolean> {
  if (!secret || !/^\d{1,12}$/.test(ts) || !/^[0-9a-f]{64}$/.test(signature)) return false;
  if (Math.abs(nowS - Number(ts)) > MAX_SKEW_S) return false;
  // The timestamp is signed as the exact header text, like every other part of the request. subtle.verify
  // recomputes the MAC and compares it in constant time.
  return crypto.subtle.verify("HMAC", await hmacKey(secret, "verify"), fromHex(signature), await message(ts, method, path, body));
}

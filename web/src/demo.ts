// Demo mode: sign in from the portfolio link (#demo=<ticket>) and read the demo's clock and budget.
import { errorMessage, request } from "./api";
import { setCode } from "./storage";

export const REDEEM_FAILED = "This link was already used or has expired.";
export const PORTFOLIO_URL = "https://arubad.github.io";

export interface DemoInfo {
  pass: string;
  ends_at: string;
  budget_usd: number;
}

export interface DemoStatus {
  active: boolean;
  redeemed_at: string | null;
  ends_at: string | null;
  signin_deadline: string | null;
  budget_usd: number;
  spent_usd: number;
  ended: boolean;
  budget_left_usd: number;
  /** The server's clock (UTC ISO) when it answered; the banner counts down against it. */
  now?: string;
}

/** A failed sign-in; `message` is what the visitor sees. */
export class DemoRedeemError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "DemoRedeemError";
  }
}

export function parseDemoTicket(hash: string): string | null {
  const m = /^#demo=(.+)$/.exec(hash);
  if (!m) return null;
  try {
    return decodeURIComponent(m[1]);
  } catch {
    return m[1];
  }
}

/**
 * Trades the ticket in `#demo=<ticket>` for a pass, keeps it in sessionStorage and strips the hash. No hash: null.
 * Any answer from the server removes the hash (a ticket is single use); a 401 throws DemoRedeemError.
 */
export async function redeemFromHash(
  fetchFn: typeof fetch = (...a) => fetch(...a),
  loc: Location = window.location,
  hist: History = window.history,
): Promise<DemoInfo | null> {
  const ticket = parseDemoTicket(loc.hash);
  if (ticket === null) return null;
  const res = await fetchFn("/api/demo/redeem", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ticket }),
  });
  hist.replaceState(null, "", loc.pathname + loc.search);
  const body: unknown = await res.json().catch(() => null);
  if (res.status === 401) throw new DemoRedeemError(REDEEM_FAILED);
  if (!res.ok) throw new DemoRedeemError(errorMessage(res.status, body));
  const info = body as DemoInfo;
  setCode(info.pass, { session: true });
  return info;
}

export function getDemoStatus(): Promise<DemoStatus> {
  return request<DemoStatus>("/api/demo/status");
}

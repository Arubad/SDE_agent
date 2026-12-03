// Pure coordinator state machine. No Cloudflare imports; `now` is always a parameter.

export type Phase = "idle" | "requested" | "live" | "live_waiting";
export type Line = { at: number; text: string };
export type State = {
  phase: Phase; requestNo: number; demoNo: number; visitor?: string; requestedAt?: number; lastPollAt?: number;
  liveAt?: number; url?: string; signinDeadline?: string; budgetUsd?: number;
  tgMessageId?: number; lines: Line[];
};
export type Effect = { kind: "notify"; text: string } | { kind: "summary" };
export type EventType = "video_started" | "video_finished" | "page_closed" | "banner_clicked";
export type LiveBody = { url: string; signinDeadline: string; budgetUsd: number };
export type OfflineBody = { reason: string; spentUsd: number; monthUsd: number };
export type Reply = { status?: string; requestedAt?: number; elapsedS?: number; url?: string; signinDeadline?: string; ok?: boolean };
export type Result = {
  state: State; reply: Reply; effects: Effect[];
  // What a `summary` effect should render when the new state no longer holds it (a reset to idle).
  snapshot?: State;
};

export const MAX_LINES = 200;
export const ABANDON_MS = 2 * 60_000;
export const EXPIRE_MS = 30 * 60_000;
export const LIVE_MAX_MS = 60 * 60_000;

// requestNo is the visitor-facing request number; demoNo counts demos (idle -> requested or live_waiting)
// and is used only to tell a stale queued effect from the current demo.
export const initialState = (): State => ({ phase: "idle", requestNo: 0, demoNo: 0, lines: [] });

const withLine = (s: State, now: number, text: string): State => ({
  ...s, lines: [...s.lines, { at: now, text }].slice(-MAX_LINES),
});
const reset = (s: State): State => ({ phase: "idle", requestNo: s.requestNo, demoNo: s.demoNo, lines: [] });
const ok = (state: State): Result => ({ state, reply: { ok: true }, effects: [] });

export const EVENT_TEXT: Record<EventType, string> = {
  video_started: "started the walkthrough video",
  video_finished: "finished the walkthrough video",
  page_closed: "closed the page",
  banner_clicked: "clicked the demo banner",
};

// The waiting visitor is gone: buzz the owner and finalise the summary (R-P3-26).
const visitorLeft = (s: State, now: number): Result =>
  endWith(s, now, "visitor left before the demo", [{ kind: "notify", text: `Visitor left before the demo (#${s.requestNo})` }]);

/** True when a request from a new visitor would start a demo or join one nobody holds (counts toward the
 *  global /request ceiling; a busy reply does not). */
export const createsRequest = (s: State): boolean => s.phase === "idle" || s.phase === "live_waiting";

export function request(s: State, now: number, visitor: string): Result {
  if (s.phase === "idle") {
    const requestNo = s.requestNo + 1;
    const state = withLine(
      { phase: "requested", requestNo, demoNo: s.demoNo + 1, visitor, requestedAt: now, lastPollAt: now, lines: [] },
      now, "requested: run ./demo up within 10 min");
    return {
      state, reply: { status: "requested", requestedAt: now, elapsedS: 0 },
      effects: [{ kind: "notify", text: `Live demo request #${requestNo}` }, { kind: "summary" }],
    };
  }
  if (s.visitor === visitor && (s.phase === "requested" || s.phase === "live")) {
    const r = status(s, now, visitor);
    return { ...r, reply: { ...r.reply } };
  }
  if (s.phase === "live_waiting") {
    const requestNo = s.requestNo + 1;
    const state = withLine({ ...s, phase: "live", requestNo, visitor, requestedAt: now, lastPollAt: now }, now, "visitor arrived; demo already live");
    return {
      state, reply: { status: "live", requestedAt: now, elapsedS: 0, url: s.url, signinDeadline: s.signinDeadline },
      effects: [{ kind: "notify", text: `Visitor arrived (#${requestNo}); demo already live` }, { kind: "summary" }],
    };
  }
  return { state: s, reply: { status: "busy" }, effects: [] };
}

export function status(s: State, now: number, visitor?: string): Result {
  const mine = visitor !== undefined && s.visitor !== undefined && visitor === s.visitor && (s.phase === "requested" || s.phase === "live");
  if (!mine) {
    // open: a demo is live and nobody holds it, so a new /request joins it (R-P3-19).
    const other = s.phase === "live_waiting" ? "open" : s.visitor !== undefined && s.phase !== "idle" ? "busy" : "idle";
    return { state: s, reply: { status: other }, effects: [] };
  }
  const state: State = { ...s, lastPollAt: now };
  const reply: Reply = { status: s.phase, requestedAt: s.requestedAt, elapsedS: Math.floor((now - (s.requestedAt ?? now)) / 1000) };
  if (s.phase === "live") { reply.url = s.url; reply.signinDeadline = s.signinDeadline; }
  return { state, reply, effects: [] };
}

export function event(s: State, now: number, visitor: string, type: EventType): Result {
  if (s.phase === "idle" || s.visitor === undefined || visitor !== s.visitor) return ok(s);
  if (type === "page_closed" && s.phase === "requested") return visitorLeft(s, now);
  return { state: withLine(s, now, EVENT_TEXT[type]), reply: { ok: true }, effects: [{ kind: "summary" }] };
}

export function live(s: State, now: number, body: LiveBody): Result {
  if (s.phase === "live" || s.phase === "live_waiting") {
    // Idempotent retry: refresh the details only, no new line, no effects. A different url is a restarted
    // demo, which gets its own 60 minutes (R-P3-26).
    const liveAt = body.url === s.url ? s.liveAt : now;
    return ok({ ...s, liveAt, url: body.url, signinDeadline: body.signinDeadline, budgetUsd: body.budgetUsd });
  }
  const base = { ...s, liveAt: now, url: body.url, signinDeadline: body.signinDeadline, budgetUsd: body.budgetUsd };
  const next: State = s.phase === "requested" ? { ...base, phase: "live" } : { ...base, phase: "live_waiting", demoNo: s.demoNo + 1, lines: [] };
  return { state: withLine(next, now, "demo live (you ran ./demo up)"), reply: { ok: true }, effects: [{ kind: "summary" }] };
}

export function progress(s: State, now: number, line: string): Result {
  if (s.phase === "idle") return ok(s);
  return { state: withLine(s, now, line), reply: { ok: true }, effects: [{ kind: "summary" }] };
}

const endWith = (s: State, now: number, text: string, extra: Effect[] = []): Result => {
  const snapshot = withLine(s, now, text);
  return { state: reset(s), snapshot, reply: { ok: true }, effects: [...extra, { kind: "summary" }] };
};

export function offline(s: State, now: number, body: OfflineBody): Result {
  if (s.phase === "idle") return ok(s);
  if (s.phase === "requested") {
    // ./demo failed before /live (or ./demo down): the visitor keeps waiting for the next ./demo up (R-P3-20).
    const text = `./demo stopped before going live (${body.reason})`;
    if (s.lines.at(-1)?.text === text) return ok(s); // a retried /offline (R-P3-2)
    return { state: withLine(s, now, text), reply: { ok: true }, effects: [{ kind: "summary" }] };
  }
  const text = `demo ended: ${body.reason} · spent $${body.spentUsd.toFixed(2)} · month $${body.monthUsd.toFixed(2)} of $10`;
  return endWith(s, now, text);
}

export function tick(s: State, now: number): Result {
  if (s.phase === "requested") {
    const at = s.requestedAt ?? now;
    if (now - at >= EXPIRE_MS) return endWith(s, now, "request expired");
    if (now - (s.lastPollAt ?? at) >= ABANDON_MS) return visitorLeft(s, now);
  } else if ((s.phase === "live" || s.phase === "live_waiting") && now - (s.liveAt ?? now) >= LIVE_MAX_MS) {
    return endWith(s, now, "cleared: no /offline received");
  }
  return ok(s);
}

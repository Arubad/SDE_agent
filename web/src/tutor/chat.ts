// The tutor chat's state machine and helpers: a pure reducer over the turn's SSE events, span lanes for the
// timeline, and the driver that runs one turn. Nothing here touches React.
import { ApiError } from "../api";
import { type EventHandler, streamEvents } from "../stream";

// --- shapes (backend/tutor/tutor/state.py, tutor_api.py) ---------------------------------------------------

export interface RoadmapSource {
  n?: number;
  title?: string;
  section?: string;
  url?: string;
  source_type?: string;
  text?: string;
}
export interface WebSource {
  url: string;
  title: string;
}
export interface Sources {
  roadmap: RoadmapSource[];
  web: WebSource[];
}

export interface Resource {
  title: string;
  url: string | null;
  kind: string;
}
export interface TodaySkill {
  id: string;
  title: string;
  objectives: string[];
  mastery: number;
  weak_spots: string[];
  resources: Resource[];
}
export interface Today {
  session: { index: number; date: string; skills: string[]; minutes: number } | null;
  skills: TodaySkill[];
}

export interface Grade {
  id: string;
  score: number;
  feedback: string;
  /** What the learner answered; absent on results from before it was sent. */
  given?: string;
  /** The reference answer. */
  answer: string;
  explanation: string;
}
export interface QuizResult {
  skill_id: string;
  grades: Grade[];
  mastery: { before: number; after: number };
}

export interface SessionStartInterrupt {
  kind: "session_start";
  trigger: string;
  last: { id: string; title: string | null; date: string | null; summary: string | null } | null;
  earlier: { id: string; title: string | null; date: string | null }[];
  /** `recap_last`, `recap_earlier` (only with earlier sessions), `warm_up`, `skip`. */
  options: string[];
}
export interface QuizQuestion {
  id: string;
  type: "mcq" | "short";
  prompt: string;
  options?: string[] | null;
}
export interface QuizInterrupt {
  kind: "quiz";
  skill_id: string;
  questions: QuizQuestion[];
}
export interface ApprovalInterrupt {
  kind: "approval";
  id: string;
  action: string;
  summary: string;
  payload: unknown;
  /** ISO time after which the card can no longer be answered. */
  expiresAt?: string;
}
export type Interrupt = SessionStartInterrupt | QuizInterrupt | ApprovalInterrupt | { kind: string; [k: string]: unknown };

export interface Span {
  name: string;
  kind: string;
  start_ms: number;
  duration_ms: number;
  status?: string;
  [k: string]: unknown;
}
export interface TurnTrace {
  trace_id: string;
  total_ms: number;
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd: number;
  spans: Span[];
  /** The OpenTelemetry trace id (32 hex); absent on turns recorded before it existed. */
  otel_trace_id?: string;
  /** The trace's page in Phoenix: only on the owner's stack, never in the demo. */
  phoenix_url?: string;
  [k: string]: unknown;
}

export interface ChatMessage {
  role: "user" | "assistant" | "result";
  text: string;
  sources?: Sources;
  notice?: string | null;
  quiz?: QuizResult;
}

export interface ChatState {
  messages: ChatMessage[];
  /** The reply text streamed so far, before the final `reply` arrives. */
  streaming: string;
  pending: Interrupt | null;
  today: Today | null;
  /** One trace per finished turn, oldest first. */
  timeline: TurnTrace[];
  error: string | null;
  /** The slug of a roadmap the research action created. */
  created: string | null;
  /** An `interrupt` arrived in the turn that is running: its `done` must not clear `pending`. */
  interrupted: boolean;
}

export const initial: ChatState = {
  messages: [],
  streaming: "",
  pending: null,
  today: null,
  timeline: [],
  error: null,
  created: null,
  interrupted: false,
};

/** Events the reducer takes: the server's turn events plus four local ones (`turn_start`, `user`, `loaded`, `reset`). */
export type ChatEvent = { type: string; [k: string]: unknown };

export const DID_NOT_FINISH = "The turn didn't finish. Your session is saved; try again.";

/** The session the server holds (GET /api/sessions/{id}), as the reducer wants it. */
export interface ServerState {
  messages: unknown;
  /** Each reply's sources, by the reply's index in `messages`. */
  reply_sources?: Record<string, Sources>;
  today: Today | null;
  pending: Interrupt | null;
  approval?: { status: string; expires_at: string } | null;
}

/** An approval card carries its expiry: from the `interrupt` event's `expires_at`, or the session's `approval`. */
function withExpiry(value: Interrupt | null, expiresAt: unknown): Interrupt | null {
  if (value?.kind !== "approval" || typeof expiresAt !== "string") return value;
  return { ...(value as ApprovalInterrupt), expiresAt };
}

export function reduce(state: ChatState, ev: ChatEvent): ChatState {
  switch (ev.type) {
    case "turn_start":
      return { ...state, streaming: "", error: null, interrupted: false };
    case "user":
      return { ...state, messages: [...state.messages, { role: "user", text: String(ev.text) }] };
    case "reply_delta":
      return { ...state, streaming: ev.reset ? "" : state.streaming + String(ev.delta ?? "") };
    case "reply":
      return {
        ...state,
        streaming: "",
        messages: [
          ...state.messages,
          {
            role: "assistant",
            text: String(ev.text ?? ""),
            sources: (ev.sources as Sources | undefined) ?? { roadmap: [], web: [] },
            notice: (ev.notice as string | null | undefined) ?? null,
          },
        ],
      };
    case "interrupt":
      return { ...state, pending: withExpiry(ev.value as Interrupt, ev.expires_at), interrupted: true };
    case "plan":
      return { ...state, today: ev.today as Today };
    case "quiz_result": {
      const quiz = { skill_id: String(ev.skill_id), grades: ev.grades as Grade[], mastery: ev.mastery as QuizResult["mastery"] };
      return { ...state, messages: [...state.messages, { role: "result", text: "Quiz graded", quiz }] };
    }
    case "roadmap_created":
      return { ...state, created: String(ev.slug) };
    case "error":
      return { ...state, error: String(ev.message ?? "Something went wrong.") };
    case "done":
      return {
        ...state,
        streaming: "",
        timeline: [...state.timeline, ev.trace as TurnTrace],
        pending: state.interrupted ? state.pending : null,
        interrupted: false,
      };
    case "reset":
      return initial; // a different session: nothing of the old one (timeline, created roadmap, error) carries over
    case "loaded": {
      const s = ev.session as ServerState;
      return {
        ...state,
        messages: messagesFromServer(s.messages, s.reply_sources),
        streaming: "",
        pending: withExpiry(s.pending ?? null, s.approval?.expires_at),
        today: s.today ?? state.today,
        interrupted: false,
      };
    }
    default:
      return state; // `node` and anything newer
  }
}

// --- restored messages ------------------------------------------------------------------------------------

const LEADING_BLOCK = /^\s*<(context|summary)>[\s\S]*?<\/\1>\s*/;

/** A stored user message begins with the teacher's volatile `<context>` block (and maybe a `<summary>`): drop them. */
export function stripContext(text: string): string {
  let out = text;
  for (let m = LEADING_BLOCK.exec(out); m; m = LEADING_BLOCK.exec(out)) out = out.slice(m[0].length);
  return out;
}

function contentText(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((b) => (typeof b === "string" ? b : b && typeof b === "object" && typeof (b as { text?: unknown }).text === "string" ? (b as { text: string }).text : ""))
      .join("");
  }
  return "";
}

/**
 * The stored `{role, content}` messages as chat messages; only user and assistant turns with text are shown. A reply
 * gets back its sources from `sources`, keyed by its index in `raw`, so its `[n]` markers and links work again.
 */
export function messagesFromServer(raw: unknown, sources: Record<string, Sources> = {}): ChatMessage[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatMessage[] = [];
  raw.forEach((m: unknown, i) => {
    if (!m || typeof m !== "object") return;
    const { role, content } = m as { role?: unknown; content?: unknown };
    if (role !== "user" && role !== "assistant") return;
    const text = contentText(content);
    const shown = role === "user" ? stripContext(text) : text;
    if (!shown.trim()) return;
    const kept = role === "assistant" ? sources[String(i)] : undefined;
    out.push(kept ? { role, text: shown, sources: kept } : { role, text: shown });
  });
  return out;
}

// --- timeline -----------------------------------------------------------------------------------------------

/**
 * Lane assignment for overlapping spans (greedy interval scheduling). Returns lanes: each lane is a list of
 * indexes into `spans`, in start order, whose `[start_ms, start_ms + duration_ms)` intervals do not overlap.
 * A span goes in the first lane that is free at its start, else opens a new lane, so spans that run at the same
 * time land in different lanes: `[[0, 1], [2]]` is span 0 then span 1 in lane 0, with span 2 alongside in lane 1.
 */
export function lanes(spans: { start_ms: number; duration_ms: number }[]): number[][] {
  const order = spans.map((_, i) => i).sort((a, b) => spans[a].start_ms - spans[b].start_ms || a - b);
  const out: number[][] = [];
  const ends: number[] = [];
  for (const i of order) {
    const { start_ms, duration_ms } = spans[i];
    let lane = ends.findIndex((end) => end <= start_ms);
    if (lane === -1) {
      lane = out.length;
      out.push([]);
      ends.push(0);
    }
    out[lane].push(i);
    ends[lane] = start_ms + duration_ms;
  }
  return out;
}

export interface WaterfallRow {
  span: Span;
  /** Where the bar starts and how wide it is, as percentages of the turn's time axis. */
  leftPct: number;
  widthPct: number;
}

const MIN_BAR_PCT = 0.5;

/**
 * A turn's spans in start order, each placed on the turn's time axis. The axis is the turn's `total_ms`, or longer if
 * a span ends after it; a 0 ms span still gets a visible sliver, and no bar runs past the end of the track.
 */
export function waterfall(t: TurnTrace): WaterfallRow[] {
  const axis = Math.max(t.total_ms, ...t.spans.map((s) => s.start_ms + s.duration_ms), 1);
  return t.spans
    .map((span, i) => ({ span, i }))
    .sort((a, b) => a.span.start_ms - b.span.start_ms || a.i - b.i)
    .map(({ span }) => {
      const widthPct = Math.min(100, Math.max((span.duration_ms / axis) * 100, MIN_BAR_PCT));
      const leftPct = Math.min((span.start_ms / axis) * 100, 100 - widthPct);
      return { span, leftPct, widthPct };
    });
}

const SHOWN_IN_ROW = new Set(["name", "kind", "start_ms", "duration_ms", "status"]);

/** A span's recorded attributes as [key, text] pairs (objects as JSON), minus what its row already shows. */
export function spanDetails(span: Span): [string, string][] {
  return Object.entries(span)
    .filter(([k, v]) => !SHOWN_IN_ROW.has(k) && v !== null && v !== undefined)
    .map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : String(v)]);
}

/** Cache reads as a share of every prompt token (fresh input, cache reads and cache writes); 0 with no tokens. */
export function cacheHitRate(t: TurnTrace): number {
  const total = t.input_tokens + t.cache_read_tokens + t.cache_write_tokens;
  return total > 0 ? t.cache_read_tokens / total : 0;
}

/**
 * A turn's tokens. With prompt caching, `input_tokens` counts only the prompt that was neither read from nor
 * written to the cache, so "in" is all three together, with the reads and writes shown in brackets.
 */
export function tokenText(t: TurnTrace): string {
  const prompt = t.input_tokens + t.cache_read_tokens + t.cache_write_tokens;
  const cache = t.cache_read_tokens || t.cache_write_tokens
    ? ` (${t.cache_read_tokens} cached, ${t.cache_write_tokens} written)` : "";
  return `${prompt} in${cache} / ${t.output_tokens} out`;
}

export function costText(usd: number): string {
  return `$${usd.toFixed(4)}`;
}

// --- running a turn -------------------------------------------------------------------------------------------

export type TurnBody = { text: string } | { action: string; topic?: string } | { resume: unknown };
type Streamer = (
  path: string,
  onEvent: EventHandler,
  signal: AbortSignal,
  init?: { method: "POST"; body: unknown },
) => Promise<void>;

/**
 * POST one turn and feed its events to `dispatch`. Resolves true when the stream ended with `done`; false when
 * it ended without one (the caller reloads the session): then an `error` event is dispatched, unless the server
 * already sent one (its message is the more specific one). HTTP errors throw
 * `ApiError`; show them with `turnErrorText`.
 */
export async function runTurn(
  path: string,
  body: TurnBody,
  dispatch: (ev: ChatEvent) => void,
  signal: AbortSignal,
  stream: Streamer = streamEvents,
): Promise<boolean> {
  let finished = false;
  let errored = false;
  dispatch({ type: "turn_start" });
  await stream(
    path,
    (name, data) => {
      if (name === "done") finished = true;
      if (name === "error") errored = true;
      const fields = data && typeof data === "object" ? (data as object) : {};
      dispatch({ ...fields, type: name });
    },
    signal,
    { method: "POST", body },
  );
  if (!finished && !errored && !signal.aborted) dispatch({ type: "error", message: DID_NOT_FINISH });
  return finished;
}

/** The resume answers for exactly the quiz's current questions: stale keys from an earlier card are dropped. */
export function quizAnswers(questions: { id: string }[], answers: Record<string, string>): Record<string, string> {
  return Object.fromEntries(questions.map((q) => [q.id, answers[q.id] ?? ""]));
}

export function turnErrorText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 409 && !/ended/i.test(err.message)) return "Another turn is still running.";
    return err.message;
  }
  return err instanceof Error ? err.message : "Something went wrong.";
}

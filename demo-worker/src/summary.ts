import type { State } from "./machine";

export const DEFAULT_TZ = "Europe/London";
export const SUMMARY_LINES = 40;
export const SUMMARY_MAX = 4000; // the summary stays strictly under this (Telegram allows 4096)

function clock(tz: string | undefined): (ms: number) => string {
  let f: Intl.DateTimeFormat;
  try {
    f = new Intl.DateTimeFormat("en-GB", { timeZone: tz || DEFAULT_TZ, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  } catch {
    // An invalid OWNER_TZ falls back rather than breaking every summary.
    f = new Intl.DateTimeFormat("en-GB", { timeZone: DEFAULT_TZ, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  }
  return (ms) => f.format(new Date(ms));
}

/** `Live demo request #N · HH:MM`, then the last 40 lines as `HH:MM  text`, under 4,000 characters. */
export function formatSummary(s: State, tz?: string): string {
  const hhmm = clock(tz);
  const startedAt = s.requestedAt ?? s.liveAt ?? s.lines[0]?.at;
  const header = `Live demo request #${s.requestNo}` + (startedAt === undefined ? "" : ` · ${hhmm(startedAt)}`);
  const lines = s.lines.slice(-SUMMARY_LINES).map((l) => `${hhmm(l.at)}  ${l.text}`);
  // Drop the oldest lines until it fits; a single oversized line is cut.
  let total = header.length + lines.reduce((n, l) => n + 1 + l.length, 0);
  while (lines.length > 1 && total >= SUMMARY_MAX) total -= 1 + lines.shift()!.length;
  if (lines.length === 1 && total >= SUMMARY_MAX) lines[0] = lines[0].slice(0, SUMMARY_MAX - header.length - 2);
  return [header, ...lines].join("\n");
}

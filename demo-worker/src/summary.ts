import type { State } from "./machine";

// Placeholder; the real format (header, last 40 lines, timezone) arrives with telegram.ts.
export function formatSummary(s: State): string {
  return [`Live demo request #${s.requestNo}`, ...s.lines.map((l) => l.text)].join("\n");
}

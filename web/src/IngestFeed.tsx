import { useLayoutEffect, useRef, useState } from "react";
import type { FeedLine } from "./api";
import type { Stage } from "./ingestStage";

const MAX_LINES = 500;
const STAGES: { id: Stage; label: string }[] = [
  { id: "plan", label: "Plan" },
  { id: "fetch", label: "Fetch & transcribe" },
  { id: "embed", label: "Chunk & embed" },
  { id: "gaps", label: "Check gaps" },
  { id: "ready", label: "Ready" },
];

const pad = (n: number) => String(n).padStart(2, "0");

export function clock(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "--:--:--" : `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function elapsedText(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  return `${pad(Math.floor(s / 60))}:${pad(s % 60)}`;
}

/**
 * The live ingestion log: stage chips, an elapsed/spend header and one line per step. Lines render as plain text.
 * Only the last 500 show until "Show N earlier lines" is pressed; the view follows new lines unless scrolled up.
 */
export function IngestFeed({
  lines,
  stage,
  elapsedS,
  spentUsd,
}: {
  lines: FeedLine[];
  stage: Stage;
  elapsedS: number;
  spentUsd: number | undefined;
}) {
  const [showAll, setShowAll] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const hidden = showAll ? 0 : Math.max(0, lines.length - MAX_LINES);
  const shown = hidden > 0 ? lines.slice(hidden) : lines;
  const current = STAGES.findIndex((s) => s.id === stage);

  useLayoutEffect(() => {
    const el = box.current;
    if (el && pinned.current) el.scrollTop = el.scrollHeight;
  }, [lines.length]);

  return (
    <div className="feed" data-testid="ingest-feed">
      <div className="feed-head">
        <div className="feed-chips">
          {STAGES.map((s, i) => {
            const done = i < current || (s.id === "ready" && stage === "ready");
            const on = i === current && stage !== "ready";
            return (
              <span key={s.id} className={`feed-chip${done ? " feed-chip-done" : ""}${on ? " feed-chip-on" : ""}`}>
                {done ? `✓ ${s.label}` : s.label}
              </span>
            );
          })}
        </div>
        <span className="feed-meter">
          {elapsedText(elapsedS)} elapsed{spentUsd === undefined ? "" : ` · $${spentUsd.toFixed(3)} spent`}
        </span>
      </div>
      <div
        className="feed-lines"
        ref={box}
        role="log"
        aria-label="Ingestion log"
        onScroll={(e) => {
          const el = e.currentTarget;
          pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
        }}
      >
        {hidden > 0 && (
          <button type="button" className="feed-more" onClick={() => setShowAll(true)}>
            Show {hidden} earlier lines
          </button>
        )}
        {shown.length === 0 && <p className="feed-empty">Waiting for the first steps…</p>}
        {shown.map((l) => (
          <div key={l.id} className={`feed-line feed-${l.level}`}>
            <span className="feed-time">{clock(l.at)}</span>
            <span className={`feed-actor feed-actor-${l.actor}`}>{l.actor}</span>
            <span className="feed-text">{l.text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

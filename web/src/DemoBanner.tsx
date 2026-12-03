import { useEffect, useRef, useState } from "react";
import { ApiError } from "./api";
import { type DemoStatus, getDemoStatus, PORTFOLIO_URL } from "./demo";

export const POLL_MS = 30_000;
const AMBER_MS = 5 * 60_000;

export function formatRemaining(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

export const isAmber = (ms: number): boolean => ms < AMBER_MS;

const usd = (n: number) => `$${n.toFixed(2)}`;

/** Server clock minus client clock (ms), from the status's `now`; 0 when it is missing or unreadable. */
export function clockOffsetMs(serverNow: string | undefined, clientNow: number): number {
  const server = serverNow ? Date.parse(serverNow) : Number.NaN;
  return Number.isFinite(server) ? server - clientNow : 0;
}

/** Milliseconds left, from the absolute `ends_at` against server time (the client clock plus `offsetMs`). */
export function remainingMs(status: DemoStatus, clientNow: number, offsetMs = 0): number {
  return status.ends_at ? Date.parse(status.ends_at) - (clientNow + offsetMs) : 0;
}

/** Over: the server says so, or a signed-in demo's countdown (in server time) reached zero. */
export function demoOver(status: DemoStatus, clientNow: number, offsetMs: number): boolean {
  return status.ended || (status.ends_at !== null && remainingMs(status, clientNow, offsetMs) <= 0);
}

/** The strip under the top bar. `now` (ms) comes from a client clock, so it counts down between polls; `offsetMs`
 * corrects it to the server's clock. */
export function DemoBanner({ status, now, offsetMs = 0 }: { status: DemoStatus; now: number; offsetMs?: number }) {
  const left = remainingMs(status, now, offsetMs);
  if (status.ended || left <= 0) {
    return (
      <div className="demo-banner demo-banner-ended" role="status">
        This demo has ended.
      </div>
    );
  }
  return (
    <div className={`demo-banner${isAmber(left) ? " demo-banner-amber" : ""}`} role="status">
      Live demo · {formatRemaining(left)} left · {usd(status.budget_left_usd)} of {usd(status.budget_usd)} left
    </div>
  );
}

/**
 * Polls the status every 30 s and ticks every second, counting down against the server's clock (re-synced from
 * `now` at each poll). Calls `onEnded` once when the demo is over (the server says ended, or the countdown hits
 * zero); polling stops then and on unmount.
 */
export function DemoBannerLive({ onEnded }: { onEnded?: () => void }) {
  const [status, setStatus] = useState<DemoStatus | null>(null);
  const [offsetMs, setOffsetMs] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const endedRef = useRef(onEnded);
  endedRef.current = onEnded;

  useEffect(() => {
    let stopped = false;
    let latest: DemoStatus | null = null;
    let offset = 0;
    let poll: ReturnType<typeof setInterval> | undefined;
    let tick: ReturnType<typeof setInterval> | undefined;
    const stop = () => {
      stopped = true;
      clearInterval(poll);
      clearInterval(tick);
    };
    const end = () => {
      if (stopped) return;
      stop();
      endedRef.current?.();
    };
    const refresh = async () => {
      try {
        const next = await getDemoStatus();
        if (stopped) return;
        latest = next;
        offset = clockOffsetMs(next.now, Date.now());
        setStatus(next);
        setOffsetMs(offset);
        if (demoOver(next, Date.now(), offset)) end();
      } catch (err) {
        // A 410 also reaches the App through onDemoEnded. Other failures just retry at the next poll.
        if (err instanceof ApiError && err.status === 410) stop();
      }
    };
    void refresh();
    poll = setInterval(() => void refresh(), POLL_MS);
    tick = setInterval(() => {
      const t = Date.now();
      setNow(t);
      if (latest !== null && demoOver(latest, t, offset)) end();
    }, 1000);
    return stop;
  }, []);

  return status === null ? null : <DemoBanner status={status} now={now} offsetMs={offsetMs} />;
}

/** A full-page message with a way back to the portfolio (ended demo, missing or used link). */
export function DemoMessageScreen({ message, detail }: { message: string; detail?: string }) {
  return (
    <section className="card passcode stack" role="status">
      <h2>{message}</h2>
      {detail && <p className="muted">{detail}</p>}
      <p>
        <a href={PORTFOLIO_URL}>Back to arubad.github.io</a>
      </p>
    </section>
  );
}

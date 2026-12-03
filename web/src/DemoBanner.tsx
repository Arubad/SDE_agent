import { useEffect, useState } from "react";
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

/** Milliseconds left, from the absolute `ends_at` against the caller's clock `now`. */
export function remainingMs(status: DemoStatus, now: number): number {
  return status.ends_at ? Date.parse(status.ends_at) - now : 0;
}

/** The strip under the top bar. `now` (ms) comes from a client clock, so it counts down between polls. */
export function DemoBanner({ status, now }: { status: DemoStatus; now: number }) {
  const left = remainingMs(status, now);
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

/** Polls the status every 30 s and ticks every second; polling stops once the demo has ended and on unmount. */
export function DemoBannerLive() {
  const [status, setStatus] = useState<DemoStatus | null>(null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    let stopped = false;
    let poll: ReturnType<typeof setInterval> | undefined;
    let tick: ReturnType<typeof setInterval> | undefined;
    const stop = () => {
      stopped = true;
      clearInterval(poll);
      clearInterval(tick);
    };
    const refresh = async () => {
      try {
        const next = await getDemoStatus();
        if (stopped) return;
        setStatus(next);
        if (next.ended) stop();
      } catch (err) {
        // A 410 also reaches the App through onDemoEnded. Other failures just retry at the next poll.
        if (err instanceof ApiError && err.status === 410) stop();
      }
    };
    void refresh();
    poll = setInterval(() => void refresh(), POLL_MS);
    tick = setInterval(() => setNow(Date.now()), 1000);
    return stop;
  }, []);

  return status === null ? null : <DemoBanner status={status} now={now} />;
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

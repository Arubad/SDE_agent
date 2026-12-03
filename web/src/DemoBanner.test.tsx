import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { clockOffsetMs, DemoBanner, demoOver, formatRemaining, isAmber, remainingMs } from "./DemoBanner";
import type { DemoStatus } from "./demo";

const NOW = Date.parse("2026-12-03T10:00:00Z");
const status = (over: Partial<DemoStatus> = {}): DemoStatus => ({
  active: true,
  redeemed_at: "2026-12-03T09:27:50Z",
  ends_at: "2026-12-03T10:32:10Z",
  signin_deadline: null,
  budget_usd: 1,
  spent_usd: 0.59,
  ended: false,
  budget_left_usd: 0.41,
  now: "2026-12-03T10:00:00Z",
  ...over,
});

describe("DemoBanner", () => {
  it("formats time and budget", () => {
    const html = renderToStaticMarkup(<DemoBanner status={status()} now={NOW} />);
    expect(html).toContain("Live demo · 32:10 left · $0.41 of $1.00 left");
    expect(html).not.toContain("amber");
  });

  it("amber under five minutes", () => {
    const html = renderToStaticMarkup(<DemoBanner status={status({ ends_at: "2026-12-03T10:04:59Z" })} now={NOW} />);
    expect(html).toContain("amber");
    expect(isAmber(5 * 60_000)).toBe(false);
    expect(isAmber(5 * 60_000 - 1)).toBe(true);
  });

  it("shows ended", () => {
    expect(renderToStaticMarkup(<DemoBanner status={status({ ended: true })} now={NOW} />)).toContain("This demo has ended.");
    expect(renderToStaticMarkup(<DemoBanner status={status()} now={Date.parse("2026-12-03T11:00:00Z")} />)).toContain(
      "This demo has ended.",
    );
  });

  it("formatRemaining clamps and pads", () => {
    expect(formatRemaining(-5)).toBe("0:00");
    expect(formatRemaining(65_000)).toBe("1:05");
    expect(formatRemaining(32 * 60_000 + 10_000)).toBe("32:10");
  });
});

describe("server clock", () => {
  it("offset is server now minus client now, 0 without a server time", () => {
    expect(clockOffsetMs("2026-12-03T10:00:00Z", NOW - 90_000)).toBe(90_000); // the client clock is 90 s behind
    expect(clockOffsetMs("2026-12-03T10:00:00Z", NOW + 30_000)).toBe(-30_000);
    expect(clockOffsetMs(undefined, NOW)).toBe(0);
    expect(clockOffsetMs("not a date", NOW)).toBe(0);
  });

  it("counts down against server time", () => {
    const clientNow = NOW - 90_000; // the visitor's clock is 90 s slow
    const offset = clockOffsetMs(status().now, clientNow);
    expect(remainingMs(status(), clientNow, offset)).toBe(32 * 60_000 + 10_000);
    expect(remainingMs(status(), clientNow)).toBe(32 * 60_000 + 10_000 + 90_000); // without it: 90 s too long
    const html = renderToStaticMarkup(<DemoBanner status={status()} now={clientNow} offsetMs={offset} />);
    expect(html).toContain("32:10 left");
  });

  it("demoOver: the server says ended, or the server-time countdown reached zero", () => {
    expect(demoOver(status(), NOW, 0)).toBe(false);
    expect(demoOver(status({ ended: true }), NOW, 0)).toBe(true);
    const clientNow = NOW + 32 * 60_000; // the client is at 10:32:00 ...
    expect(demoOver(status(), clientNow, 0)).toBe(false);
    expect(demoOver(status(), clientNow, 10_000)).toBe(true); // ... but the server is already at 10:32:10
    expect(demoOver(status({ ends_at: null, redeemed_at: null }), NOW, 0)).toBe(false); // not signed in yet
  });
});

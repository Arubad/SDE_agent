import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { DemoBanner, formatRemaining, isAmber } from "./DemoBanner";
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

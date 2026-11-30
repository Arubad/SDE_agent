import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ApprovalCard } from "./ApprovalCard";
import type { ApprovalInterrupt } from "./chat";

const card: ApprovalInterrupt = { kind: "approval", id: "c1", action: "replace_plan", summary: "Replace your plan", payload: { a: 1 } };
const render = (expiresAt?: string) =>
  renderToStaticMarkup(<ApprovalCard value={card} busy={false} onRule={() => {}} expiresAt={expiresAt} />);

describe("ApprovalCard", () => {
  it("opens the raw payload", () => {
    const html = render();
    expect(html).toContain("<details open");
    expect(html).toContain("&quot;a&quot;: 1");
  });

  it("is closed once past its expiry", () => {
    const html = render(new Date(Date.now() - 60_000).toISOString());
    expect(html).toContain("This approval expired");
    expect(html.match(/disabled=""/g)).toHaveLength(2);
    expect(html).not.toContain("Expires ");
  });

  it("shows the local expiry time while open", () => {
    const iso = new Date(Date.now() + 600_000).toISOString();
    const html = render(iso);
    expect(html).toContain("Expires");
    expect(html).toContain(new Date(iso).toLocaleString());
    expect(html).not.toContain("disabled");
  });
});

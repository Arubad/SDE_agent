import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import type { ApprovalItem, ApprovalsPage } from "./approvalsApi";

vi.mock("./approvalsApi", async (orig) => ({ ...(await orig<typeof import("./approvalsApi")>()), listApprovals: vi.fn() }));

import { ApprovalsList, loadApprovals, outcomeText } from "./Approvals";
import { listApprovals } from "./approvalsApi";

const list = vi.mocked(listApprovals);
beforeEach(() => vi.clearAllMocks());

const item = (over: Partial<ApprovalItem>): ApprovalItem => ({
  id: "a1", session_id: "s", roadmap: "k8s", roadmap_title: "Kubernetes", source: "replan", agent: "planner",
  action: "replace_plan", tool: null, summary: "Replace your plan", payload: { weeks: 4 }, payload_sha256: "0",
  status: "pending", created_at: "2026-11-30T10:00:00+00:00", decided_at: null,
  expires_at: "2026-11-30T10:15:00+00:00", outcome: null, ...over,
});

describe("ApprovalsList", () => {
  it("lists summaries, the payload and a link for a pending one", () => {
    const page: ApprovalsPage = {
      approvals: [item({}), item({ id: "a2", status: "approved", summary: "Add a roadmap" })],
      pending_count: 1,
    };
    const html = renderToStaticMarkup(<ApprovalsList page={page} />);
    expect(html).toContain("Replace your plan");
    expect(html).toContain("Add a roadmap");
    expect(html).toContain("&quot;weeks&quot;: 4");
    expect(html).toContain(`Expires ${new Date("2026-11-30T10:15:00+00:00").toLocaleString()}`);
    expect(html.match(/Open in the tutor/g)).toHaveLength(1);
    expect(html).toContain('href="#/roadmaps/k8s"');
  });

  it("says why a card ended, and links only a pending one", () => {
    const page: ApprovalsPage = {
      approvals: [
        item({ id: "e1", status: "expired", outcome: { reason: "session_ended" } }),
        item({ id: "e2", status: "expired", outcome: { reason: "abandoned" } }),
        item({ id: "d1", status: "approved", outcome: { status: "error", message: "Ingestion failed" } }),
      ],
      pending_count: 0,
    };
    const html = renderToStaticMarkup(<ApprovalsList page={page} />);
    expect(html).toContain("Dropped when the session ended");
    expect(html).toContain("Dropped when you sent a new message");
    expect(html).toContain("Failed: Ingestion failed");
    expect(html).not.toContain("Open in the tutor");
    expect(html).not.toContain("Expires ");
  });

  it("says so when empty", () => {
    expect(renderToStaticMarkup(<ApprovalsList page={{ approvals: [], pending_count: 0 }} />)).toContain("No approvals yet.");
  });
});

describe("outcomeText", () => {
  it("puts an expired card's reason in plain words", () => {
    expect(outcomeText(item({ status: "expired", outcome: { reason: "timeout" } }))).toBe("Expired after 24 hours");
    expect(outcomeText(item({ status: "expired", outcome: { reason: "abandoned" } }))).toBe(
      "Dropped when you sent a new message",
    );
    expect(outcomeText(item({ status: "expired", outcome: { reason: "session_ended" } }))).toBe(
      "Dropped when the session ended",
    );
    // past its expiry but not swept yet: the API reports it expired with no outcome
    expect(outcomeText(item({ status: "expired", outcome: null }))).toBe("Expired after 24 hours");
  });

  it("says how a decided card's run ended", () => {
    expect(outcomeText(item({ status: "approved", outcome: { status: "completed" } }))).toBe("Done");
    expect(outcomeText(item({ status: "declined", outcome: { status: "completed" } }))).toBe("Done");
    expect(outcomeText(item({ status: "approved", outcome: { status: "error", message: "Out of budget" } }))).toBe(
      "Failed: Out of budget",
    );
    expect(outcomeText(item({ status: "approved", outcome: { status: "error" } }))).toBe("Failed");
    expect(outcomeText(item({ status: "approved", outcome: { status: "interrupted" } }))).toBe(
      "Waiting on the next approval",
    );
  });

  it("says nothing when there is nothing to say", () => {
    expect(outcomeText(item({}))).toBeNull();
    expect(outcomeText(item({ status: "approved", outcome: null }))).toBeNull();
    expect(outcomeText(item({ status: "expired", outcome: { reason: "other" } }))).toBeNull();
    expect(outcomeText(item({ status: "approved", outcome: "odd" }))).toBeNull();
  });
});

describe("loadApprovals", () => {
  it("returns the page", async () => {
    const page = { approvals: [], pending_count: 2 };
    list.mockResolvedValueOnce(page);
    expect(await loadApprovals({ status: "pending" })).toBe(page);
    expect(list).toHaveBeenCalledWith({ status: "pending" });
  });

  it("rethrows an auth error", async () => {
    list.mockRejectedValueOnce(new ApiError(401, "Passcode required"));
    await expect(loadApprovals({})).rejects.toBeInstanceOf(ApiError);
  });

  it("turns other errors into a message", async () => {
    list.mockRejectedValueOnce(new Error("boom"));
    expect(await loadApprovals({})).toEqual({ error: "boom" });
  });
});

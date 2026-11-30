import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import type { ApprovalItem, ApprovalsPage } from "./approvalsApi";

vi.mock("./approvalsApi", async (orig) => ({ ...(await orig<typeof import("./approvalsApi")>()), listApprovals: vi.fn() }));

import { ApprovalsList, loadApprovals } from "./Approvals";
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

  it("says so when empty", () => {
    expect(renderToStaticMarkup(<ApprovalsList page={{ approvals: [], pending_count: 0 }} />)).toContain("No approvals yet.");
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

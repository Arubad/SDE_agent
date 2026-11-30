import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import type { Grant } from "./oauthApi";

vi.mock("./oauthApi", async (orig) => ({
  ...(await orig<typeof import("./oauthApi")>()),
  listGrants: vi.fn(),
  revokeGrant: vi.fn(),
}));

import { listGrants, revokeGrant } from "./oauthApi";
import { GrantsList, grantActions, loadGrants } from "./Settings";

const list = vi.mocked(listGrants);
const revoke = vi.mocked(revokeGrant);
beforeEach(() => vi.clearAllMocks());

const grant = (over: Partial<Grant> = {}): Grant => ({
  id: "g1",
  client_id: "https://claude.ai/oauth/mcp-client.json",
  client_name: "Claude",
  resource: "https://tutor.example.com/mcp/learner",
  scopes: ["learner:read", "learner:write"],
  created_at: "2026-11-30T10:00:00+00:00",
  last_used_at: "2026-11-30T11:00:00+00:00",
  ...over,
});

describe("GrantsList", () => {
  it("lists a grant with its server, scopes, last use and a Revoke button", () => {
    const html = renderToStaticMarkup(<GrantsList grants={[grant()]} busy={null} onRevoke={() => {}} />);
    expect(html).toContain("Claude");
    expect(html).toContain("learner");
    expect(html).toContain("learner:read, learner:write");
    expect(html).toContain(`Last used ${new Date("2026-11-30T11:00:00+00:00").toLocaleString()}`);
    expect(html).toContain(">Revoke</button>");
  });

  it("falls back to the client id and says when it was never used", () => {
    const html = renderToStaticMarkup(
      <GrantsList grants={[grant({ client_name: null, last_used_at: null })]} busy={null} onRevoke={() => {}} />,
    );
    expect(html).toContain("https://claude.ai/oauth/mcp-client.json");
    expect(html).toContain("Not used yet");
  });

  it("shows the empty text", () => {
    expect(renderToStaticMarkup(<GrantsList grants={[]} busy={null} onRevoke={() => {}} />)).toContain(
      "No MCP clients are connected.",
    );
  });
});

describe("grantActions", () => {
  it("calls revokeGrant with the grant's id", async () => {
    revoke.mockResolvedValueOnce(undefined);
    expect(await grantActions("g1").revoke()).toBeNull();
    expect(revoke).toHaveBeenCalledWith("g1");
  });

  it("returns the API's message when revoking fails", async () => {
    revoke.mockRejectedValueOnce(new ApiError(404, "No connected client with that id."));
    expect(await grantActions("g1").revoke()).toBe("No connected client with that id.");
  });

  it("passes auth errors to the caller", async () => {
    revoke.mockRejectedValueOnce(new ApiError(401, "Passcode required"));
    await expect(grantActions("g1").revoke()).rejects.toMatchObject({ status: 401 });
  });
});

describe("loadGrants", () => {
  it("returns the grants", async () => {
    const grants = [grant()];
    list.mockResolvedValueOnce(grants);
    expect(await loadGrants()).toBe(grants);
  });

  it("hides the section on 404 (not in public mode)", async () => {
    list.mockRejectedValueOnce(new ApiError(404, "Not Found"));
    expect(await loadGrants()).toBeNull();
  });

  it("rethrows an auth error", async () => {
    list.mockRejectedValueOnce(new ApiError(401, "Passcode required"));
    await expect(loadGrants()).rejects.toBeInstanceOf(ApiError);
  });

  it("turns other errors into a message", async () => {
    list.mockRejectedValueOnce(new Error("boom"));
    expect(await loadGrants()).toEqual({ error: "boom" });
  });
});

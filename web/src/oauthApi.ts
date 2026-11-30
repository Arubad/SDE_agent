// Client for the connected MCP clients (backend/tutor/oauth/routes.py `grants_router`; public mode only, 404 otherwise).
import { request } from "./api";

export interface Grant {
  id: string;
  client_id: string;
  client_name: string | null;
  /** The one MCP server URL its tokens work for, e.g. https://host/mcp/learner. */
  resource: string;
  scopes: string[];
  created_at: string;
  last_used_at: string | null;
}

export function listGrants(): Promise<Grant[]> {
  return request<Grant[]>("/api/oauth/grants");
}

export async function revokeGrant(id: string): Promise<void> {
  await request<null>(`/api/oauth/grants/${encodeURIComponent(id)}`, { method: "DELETE" });
}

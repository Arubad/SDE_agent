// Client for the Approvals API (backend/tutor/approvals_api.py).
import { request } from "./api";

export type ApprovalStatus = "pending" | "approved" | "declined" | "expired";
export const APPROVAL_STATUSES: ApprovalStatus[] = ["pending", "approved", "declined", "expired"];

export interface ApprovalItem {
  id: string;
  session_id: string;
  roadmap: string;
  roadmap_title: string;
  source: string;
  agent: string;
  action: string;
  tool: string | null;
  summary: string;
  payload: unknown;
  payload_sha256: string;
  status: ApprovalStatus;
  created_at: string;
  decided_at: string | null;
  expires_at: string;
  outcome: unknown;
}
export interface ApprovalsPage {
  approvals: ApprovalItem[];
  pending_count: number;
}
export interface ApprovalsQuery {
  status?: string;
  roadmap?: string;
  limit?: number;
}

export function listApprovals(q: ApprovalsQuery = {}): Promise<ApprovalsPage> {
  const params = new URLSearchParams();
  if (q.status) params.set("status", q.status);
  if (q.roadmap) params.set("roadmap", q.roadmap);
  if (q.limit) params.set("limit", String(q.limit));
  const qs = params.toString();
  return request<ApprovalsPage>(`/api/approvals${qs ? `?${qs}` : ""}`);
}

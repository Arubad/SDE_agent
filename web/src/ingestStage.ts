import { type Progress, TERMINAL_STATUSES } from "./api";

export type Stage = "plan" | "fetch" | "embed" | "gaps" | "ready";

const FETCH_JOBS = ["ingest_resource", "fetch_page", "expand_playlist", "video", "pdf", "github_repo"];
// Indexing, plus the work that follows it: card summaries and re-checks keep the roadmap ingesting.
const EMBED_JOBS = ["chunk_embed", "summarize_document", "recheck"];

function active(jobs: Progress["jobs"], type: string): boolean {
  const counts = jobs[type];
  return !!counts && ((counts.queued ?? 0) > 0 || (counts.running ?? 0) > 0);
}

/** Which stage of ingestion the roadmap is in, from its status and job counts. */
export function stageOf(p: Pick<Progress, "status" | "jobs">): Stage {
  if (TERMINAL_STATUSES.includes(p.status)) return "ready";
  if (p.status === "finalizing" || active(p.jobs, "agent_recover")) return "gaps";
  if (FETCH_JOBS.some((t) => active(p.jobs, t))) return "fetch";
  if (EMBED_JOBS.some((t) => active(p.jobs, t))) return "embed";
  return "plan";
}

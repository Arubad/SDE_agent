import { useEffect, useState } from "react";
import { type ApiError, isAuthError, type Roadmap } from "./api";
import {
  APPROVAL_STATUSES,
  type ApprovalItem,
  type ApprovalsPage,
  type ApprovalsQuery,
  listApprovals,
} from "./approvalsApi";

/** Fetch a page; an auth error is rethrown for the passcode screen, any other error becomes its message. */
export async function loadApprovals(q: ApprovalsQuery): Promise<ApprovalsPage | { error: string }> {
  try {
    return await listApprovals(q);
  } catch (err) {
    if (isAuthError(err)) throw err;
    return { error: err instanceof Error ? err.message : "Something went wrong." };
  }
}

const label = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const when = (iso: string) => new Date(iso).toLocaleString();

const EXPIRED_REASONS: Record<string, string> = {
  timeout: "Expired after 24 hours",
  abandoned: "Dropped when you sent a new message",
  session_ended: "Dropped when the session ended",
};

/** How the card ended, in plain words: why an expired one can no longer be answered, or how the run after a
 * decision went. Null when there is nothing to say (pending, or no outcome recorded yet). */
export function outcomeText(a: ApprovalItem): string | null {
  const o = a.outcome && typeof a.outcome === "object" ? (a.outcome as Record<string, unknown>) : null;
  if (a.status === "expired") {
    // a pending card past its expiry that the sweep has not reached yet has no outcome: it timed out
    if (o === null || o.reason === undefined) return EXPIRED_REASONS.timeout;
    return typeof o.reason === "string" ? (EXPIRED_REASONS[o.reason] ?? null) : null;
  }
  if (a.status === "pending" || o === null) return null;
  if (o.status === "completed") return "Done";
  if (o.status === "interrupted") return "Waiting on the next approval";
  if (o.status === "error") return typeof o.message === "string" && o.message ? `Failed: ${o.message}` : "Failed";
  return null;
}

function ApprovalEntry({ a }: { a: ApprovalItem }) {
  const outcome = outcomeText(a);
  return (
    <li className="card stack">
      <div className="roadmap-main">
        <strong>{a.summary}</strong>
        <span className="status">{label(a.status)}</span>
      </div>
      <p className="muted small">
        {a.roadmap_title} · {when(a.created_at)}
        {a.status === "pending" && ` · Expires ${when(a.expires_at)}`}
        {a.decided_at && ` · Decided ${when(a.decided_at)}`}
      </p>
      {outcome && <p className="small">{outcome}</p>}
      <details>
        <summary>Raw payload</summary>
        <pre className="payload">{JSON.stringify(a.payload, null, 2)}</pre>
      </details>
      {a.status === "pending" && <a href={`#/roadmaps/${encodeURIComponent(a.roadmap)}`}>Open in the tutor</a>}
    </li>
  );
}

/** The approvals, newest first. Only a pending one links to the tutor: nothing else can still be answered. */
export function ApprovalsList({ page }: { page: ApprovalsPage }) {
  if (page.approvals.length === 0) return <p className="muted empty">No approvals yet.</p>;
  return (
    <ul className="roadmaps">
      {page.approvals.map((a) => (
        <ApprovalEntry key={a.id} a={a} />
      ))}
    </ul>
  );
}

export function Approvals({
  roadmaps,
  onUnauthorized,
  onCount,
  onBack,
}: {
  roadmaps: Roadmap[];
  onUnauthorized: (err: ApiError) => void;
  onCount: (n: number) => void;
  onBack: () => void;
}) {
  const [status, setStatus] = useState("");
  const [roadmap, setRoadmap] = useState("");
  const [page, setPage] = useState<ApprovalsPage | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setError(null);
    loadApprovals({ status, roadmap }).then(
      (res) => {
        if (!live) return;
        if ("error" in res) setError(res.error);
        else {
          setPage(res);
          onCount(res.pending_count);
        }
      },
      (err) => live && onUnauthorized(err),
    );
    return () => {
      live = false;
    };
  }, [status, roadmap, onUnauthorized, onCount]);

  return (
    <section className="stack" aria-label="Approvals">
      <h2 className="page-title">Approvals</h2>
      <p className="muted">Every time the tutor asked before changing something, and what you answered.</p>
      <div className="actions">
        <label>
          Status{" "}
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">All</option>
            {APPROVAL_STATUSES.map((s) => (
              <option key={s} value={s}>
                {label(s)}
              </option>
            ))}
          </select>
        </label>
        <label>
          Roadmap{" "}
          <select value={roadmap} onChange={(e) => setRoadmap(e.target.value)}>
            <option value="">All</option>
            {roadmaps.map((r) => (
              <option key={r.id} value={r.slug}>
                {r.title}
              </option>
            ))}
          </select>
        </label>
        <button type="button" className="secondary" onClick={onBack}>
          Back
        </button>
      </div>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {page ? <ApprovalsList page={page} /> : !error && <p className="muted">Loading…</p>}
    </section>
  );
}

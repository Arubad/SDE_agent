import { useEffect, useRef, useState } from "react";
import {
  type ApiError,
  type FeedLine,
  isAuthError,
  type Progress,
  type Report,
  roadmapPath,
  TERMINAL_STATUSES,
} from "./api";
import { IngestFeed } from "./IngestFeed";
import { stageOf } from "./ingestStage";
import { AgentActivity, Proposals } from "./IngestReport";
import { reasonText, statusText } from "./format";
import { type FollowOptions, followEvents } from "./stream";

const JOB_LABELS: Record<string, string> = {
  agent_plan: "Agent: crawl plan",
  agent_recover: "Agent: recovery",
  ingest_resource: "Resources",
  fetch_page: "Pages",
  expand_playlist: "Playlists",
  video: "Videos",
  pdf: "PDFs",
  github_repo: "Repositories",
  chunk_embed: "Indexing",
  recheck: "Re-checks",
};
const JOB_STATUSES = ["queued", "running", "done", "dead"];
const RECONNECT_RETRIES = 3; // followEvents' default: backoff 1.5 s, 3 s, 6 s, then give up

/** Append `fresh` to `prev`, skipping ids already held (ids ascend, so a repeat is at or below the last one). */
function mergeLines(prev: FeedLine[], fresh: FeedLine[]): FeedLine[] {
  const last = prev.length > 0 ? prev[prev.length - 1].id : 0;
  const add = fresh.filter((l) => l.id > last);
  return add.length > 0 ? [...prev, ...add] : prev;
}

function secondsBetween(fromIso: string, toMs: number): number {
  const from = Date.parse(fromIso);
  return Number.isNaN(from) ? 0 : Math.max(0, (toMs - from) / 1000);
}

/**
 * Seconds the current run has taken: from its start (`run_started_at`, else the first line) to now, or to the last
 * line once the roadmap has settled.
 */
export function elapsedSeconds(
  lines: FeedLine[],
  runStartedAt: string | null | undefined,
  terminal: boolean,
  nowMs: number,
): number {
  const started = runStartedAt ?? lines[0]?.at;
  if (!started) return 0;
  const endMs = terminal && lines.length > 0 ? Date.parse(lines[lines.length - 1].at) : nowMs;
  return secondsBetween(started, endMs);
}

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : "The progress stream failed.";
}

export interface IngestHandlers {
  onLines: (lines: FeedLine[]) => void;
  onProgress: (progress: Progress) => void;
  onDone: (status: string) => void;
  onRetry?: FollowOptions["onRetry"];
}

/**
 * Follow a roadmap's event stream. Each (re)connect asks only for steps after the last one delivered
 * (`?after=<id>`), and a step already delivered is never passed on twice.
 */
export function followIngest(
  slug: string,
  handlers: IngestHandlers,
  signal: AbortSignal,
  opts: Omit<FollowOptions, "onRetry"> = {},
): Promise<void> {
  let lastId = 0;
  return followEvents(
    () => `${roadmapPath(slug, "/events")}?after=${lastId}`,
    (name, data) => {
      if (name === "step" && data && typeof data === "object") {
        const line = data as FeedLine;
        if (typeof line.id !== "number" || line.id <= lastId) return;
        lastId = line.id;
        handlers.onLines([line]);
      } else if (name === "progress" && data && typeof data === "object") {
        handlers.onProgress(data as Progress);
      } else if (name === "done") {
        const status = (data as { status?: unknown } | null)?.status;
        handlers.onDone(typeof status === "string" ? status : "ready");
      }
    },
    signal,
    { ...opts, onRetry: handlers.onRetry },
  );
}

function JobTable({ jobs }: { jobs: Progress["jobs"] }) {
  const types = Object.keys(jobs).sort();
  if (types.length === 0) return <p className="muted small">Waiting for the first jobs…</p>;
  const extra = [...new Set(types.flatMap((t) => Object.keys(jobs[t])))].filter((s) => !JOB_STATUSES.includes(s));
  const columns = [...JOB_STATUSES, ...extra];
  return (
    <div className="table-wrap">
      <table className="jobs-table">
        <thead>
          <tr>
            <th scope="col">Jobs</th>
            {columns.map((c) => (
              <th key={c} scope="col" className="num">
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {types.map((t) => (
            <tr key={t}>
              <th scope="row">{JOB_LABELS[t] ?? t}</th>
              {columns.map((c) => (
                <td key={c} className="num">
                  {jobs[t][c] ?? 0}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/**
 * Live ingestion progress from the roadmap's event stream. Calls `onSettled` once a terminal status arrives.
 * The stream is aborted on unmount; a stream that ends early is reopened.
 */
export function IngestProgress({
  slug,
  lastReport,
  skillTitle,
  busy,
  onSettled,
  onUnauthorized,
  onApproveProposal,
  onDismissProposal,
}: {
  slug: string;
  lastReport: Report | null;
  skillTitle: (id: string | null) => string;
  busy: boolean;
  onSettled: (status: string) => void;
  onUnauthorized: (err: ApiError) => void;
  onApproveProposal: (id: string) => void;
  onDismissProposal: (id: string) => void;
}) {
  const [progress, setProgress] = useState<Progress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [fatal, setFatal] = useState<string | null>(null);
  const [lines, setLines] = useState<FeedLine[]>([]);
  const [now, setNow] = useState(() => Date.now());
  // Callbacks change identity on every parent render; the stream effect must not restart for that.
  const handlers = useRef({ onSettled, onUnauthorized });
  handlers.current = { onSettled, onUnauthorized };

  useEffect(() => {
    const controller = new AbortController();
    followIngest(
      slug,
      {
        onLines: (fresh) => setLines((prev) => mergeLines(prev, fresh)),
        onProgress: (p) => {
          setProgress(p);
          setError(null);
        },
        onDone: (status) => handlers.current.onSettled(status),
        onRetry: (failures, err) =>
          setError(`${messageOf(err)} Reconnecting (attempt ${failures} of ${RECONNECT_RETRIES})…`),
      },
      controller.signal,
    ).catch((err: unknown) => {
      if (controller.signal.aborted) return;
      if (isAuthError(err)) handlers.current.onUnauthorized(err);
      else setFatal(`Live progress stopped: ${messageOf(err)} Reload the page to try again.`);
    });
    return () => controller.abort();
  }, [slug]);

  const terminal = TERMINAL_STATUSES.includes(progress?.status ?? "ingesting");
  useEffect(() => {
    if (terminal) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [terminal]);

  const status = progress?.status ?? "ingesting";
  const elapsedS = elapsedSeconds(lines, progress?.run_started_at, terminal, now);
  const resources = (progress?.resources ?? []).filter((r) => r.status !== "proposed" && r.status !== "dismissed");
  const agentBusy = Object.entries(progress?.jobs ?? {}).some(
    ([t, counts]) => t.startsWith("agent_") && ((counts.queued ?? 0) > 0 || (counts.running ?? 0) > 0),
  );

  return (
    <section className="stack" data-testid="ingest-progress" aria-labelledby="progress-heading">
      <div className="report-head">
        <h2 id="progress-heading">Ingesting</h2>
        <span className="status" aria-live="polite">
          {TERMINAL_STATUSES.includes(status) ? statusText(status) : `${statusText(status)}…`}
        </span>
      </div>
      {fatal ? (
        <p className="error" role="alert">
          {fatal}
        </p>
      ) : (
        error && (
          <p className="error" role="status">
            {error}
          </p>
        )
      )}
      {agentBusy && <p className="muted small">The ingestion agent is working on this roadmap.</p>}
      <IngestFeed
        lines={lines}
        stage={stageOf({ status, jobs: progress?.jobs ?? {} })}
        elapsedS={elapsedS}
        spentUsd={progress?.spent_usd}
      />
      <details className="feed-details">
        <summary>Jobs and resources</summary>
        <div className="card stack">
          <JobTable jobs={progress?.jobs ?? {}} />
        </div>
        {resources.length > 0 && (
          <ul className="card progress-resources">
            {resources.map((r) => (
              <li key={r.key}>
                <span className="cell-title">{r.title}</span>
                <span className={`status status-${r.status}`}>{r.status}</span>
                {r.status === "linked_only" ? (
                  <span className="reason">{statusText(r.status)}</span>
                ) : (
                  r.reason && <span className="reason">{reasonText(r.reason)}</span>
                )}
              </li>
            ))}
          </ul>
        )}
      </details>
      {lastReport && (
        <>
          <Proposals
            proposals={lastReport.proposals}
            skillTitle={skillTitle}
            busy={busy}
            onApprove={onApproveProposal}
            onDismiss={onDismissProposal}
          />
          <AgentActivity agent={lastReport.agent} />
        </>
      )}
    </section>
  );
}

/**
 * The feed that built a settled roadmap, on its report screen: collapsed, and loaded from the same stream (a
 * settled roadmap replays its lines, then sends `done`) only once it is first opened. No elapsed timer runs.
 */
export function IngestHistory({ slug, onUnauthorized }: { slug: string; onUnauthorized: (err: ApiError) => void }) {
  const [opened, setOpened] = useState(false);
  const [lines, setLines] = useState<FeedLine[]>([]);
  const [progress, setProgress] = useState<Progress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const handlers = useRef({ onUnauthorized });
  handlers.current = { onUnauthorized };

  useEffect(() => {
    if (!opened) return;
    const controller = new AbortController();
    followIngest(
      slug,
      {
        onLines: (fresh) => setLines((prev) => mergeLines(prev, fresh)),
        onProgress: setProgress,
        onDone: () => {},
      },
      controller.signal,
    ).catch((err: unknown) => {
      if (controller.signal.aborted) return;
      if (isAuthError(err)) handlers.current.onUnauthorized(err);
      else setError(`The feed could not be loaded: ${messageOf(err)}`);
    });
    return () => controller.abort();
  }, [slug, opened]);

  return (
    <details
      className="feed-details"
      data-testid="ingest-history"
      onToggle={(e) => {
        if (e.currentTarget.open) setOpened(true);
      }}
    >
      <summary>How this roadmap was built</summary>
      {error && (
        <p className="error" role="status">
          {error}
        </p>
      )}
      {opened && (
        <IngestFeed
          lines={lines}
          stage="ready"
          elapsedS={elapsedSeconds(lines, progress?.run_started_at, true, Date.now())}
          spentUsd={progress?.spent_usd}
        />
      )}
    </details>
  );
}

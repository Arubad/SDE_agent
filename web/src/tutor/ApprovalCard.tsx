import type { ApprovalInterrupt } from "./chat";

/** An approval interrupt: what the tutor wants to do, with the raw payload one click away. */
export function ApprovalCard({
  value,
  busy,
  onRule,
  expiresAt,
}: {
  value: ApprovalInterrupt;
  busy: boolean;
  onRule: (resume: { approved: boolean; card: string }) => void;
  expiresAt?: string;
}) {
  const due = expiresAt ? new Date(expiresAt) : null;
  const expired = due !== null && due.getTime() <= Date.now();
  return (
    <section className="card stack" aria-label="Approval needed">
      <h3>Approval needed</h3>
      <p className="para">{value.summary}</p>
      <details open>
        <summary>Raw payload</summary>
        <pre className="payload">{JSON.stringify(value.payload, null, 2)}</pre>
      </details>
      {due && !expired && <p className="muted small">Expires {due.toLocaleString()}</p>}
      {expired && <p className="error small">This approval expired. Send a message to carry on.</p>}
      <div className="actions">
        <button type="button" disabled={busy || expired} onClick={() => onRule({ approved: true, card: value.id })}>
          Approve
        </button>
        <button type="button" className="secondary" disabled={busy || expired} onClick={() => onRule({ approved: false, card: value.id })}>
          Decline
        </button>
      </div>
    </section>
  );
}

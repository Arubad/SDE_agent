import { useCallback, useEffect, useState } from "react";
import { ApiError, checkServer, getHealth, isAuthError, listServers, type ServerHealth, setServerEnabled } from "./api";
import { serverStateLabel } from "./format";
import { type Grant, listGrants, revokeGrant } from "./oauthApi";

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : "Something went wrong.";
}

/** The connected MCP clients; null when the server has none to show (404: not in public mode). An auth error is
 *  rethrown for the passcode screen, any other error becomes its message. */
export async function loadGrants(): Promise<Grant[] | null | { error: string }> {
  try {
    return await listGrants();
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return null;
    if (isAuthError(err)) throw err;
    return { error: messageOf(err) };
  }
}

/** Revoke resolves to null when done, or to the message to show; an auth error is rethrown. */
export function grantActions(id: string) {
  return {
    revoke: async (): Promise<string | null> => {
      try {
        await revokeGrant(id);
        return null;
      } catch (err) {
        if (isAuthError(err)) throw err;
        return messageOf(err);
      }
    },
  };
}

/** "learner" for https://host/mcp/learner. */
function serverOf(resource: string): string {
  return resource.replace(/\/+$/, "").split("/").pop() || resource;
}

export function GrantsList({
  grants,
  busy,
  onRevoke,
}: {
  grants: Grant[];
  busy: string | null;
  onRevoke: (id: string) => void;
}) {
  if (grants.length === 0) return <p className="muted empty">No MCP clients are connected.</p>;
  return (
    <ul className="roadmaps">
      {grants.map((g) => (
        <li key={g.id} className="card stack" data-testid={`grant-${g.id}`}>
          <div className="roadmap-main">
            <strong>{g.client_name || g.client_id}</strong>
            <code className="slug">{serverOf(g.resource)}</code>
          </div>
          <p className="muted small">
            {g.scopes.join(", ")} ·{" "}
            {g.last_used_at ? `Last used ${new Date(g.last_used_at).toLocaleString()}` : "Not used yet"}
          </p>
          <div className="server-actions">
            <button
              type="button"
              className="secondary small-button"
              disabled={busy === g.id}
              onClick={() => onRevoke(g.id)}
            >
              Revoke
            </button>
          </div>
        </li>
      ))}
    </ul>
  );
}

function ServerRow({
  server,
  busy,
  onToggle,
  onCheck,
}: {
  server: ServerHealth;
  busy: boolean;
  onToggle: () => void;
  onCheck: () => void;
}) {
  const badge = server.state === "ok" ? "badge-ok" : server.state === "disabled" ? "" : "badge-down";
  return (
    <li className="card server" data-testid={`server-${server.name}`}>
      <div className="server-main">
        <strong>{server.name}</strong>
        <code className="slug">
          {server.namespace} · {server.transport}
        </code>
        <span className={`badge ${badge}`}>
          <span className="dot" aria-hidden="true" />
          {serverStateLabel(server.state, server.error)}
        </span>
      </div>
      <div className="server-meta muted">
        <span>{server.tools} tools</span>
        {server.latency_ms !== null && <span>{server.latency_ms} ms</span>}
      </div>
      {server.note && <p className="muted">{server.note}</p>}
      {server.error && <p className="error">{server.error}</p>}
      <div className="server-actions">
        <label className="toggle">
          <input type="checkbox" checked={server.enabled} disabled={busy} onChange={onToggle} />
          <span>{server.enabled ? "On" : "Off"}</span>
        </label>
        <button type="button" className="secondary small-button" disabled={busy} onClick={onCheck}>
          Check now
        </button>
      </div>
    </li>
  );
}

export function Settings({ onUnauthorized, onBack }: { onUnauthorized: (err: ApiError) => void; onBack: () => void }) {
  const [servers, setServers] = useState<ServerHealth[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // undefined while loading; null hides the section (not in public mode)
  const [grants, setGrants] = useState<Grant[] | null | undefined>(undefined);
  const [grantError, setGrantError] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);

  const fail = useCallback(
    (err: unknown) => {
      if (isAuthError(err)) onUnauthorized(err);
      else setError(messageOf(err));
    },
    [onUnauthorized],
  );

  useEffect(() => {
    listServers().then(setServers, fail);
  }, [fail]);

  const refreshGrants = useCallback(async () => {
    // Visitors of the demo have no connected apps: hide the section.
    const health = await getHealth().catch(() => null);
    if (health?.demo_mode === true) return setGrants(null);
    const result = await loadGrants();
    if (result !== null && "error" in result) setGrantError(result.error);
    else setGrants(result);
  }, []);

  useEffect(() => {
    refreshGrants().catch(fail);
  }, [refreshGrants, fail]);

  async function revoke(id: string) {
    setRevoking(id);
    setGrantError(null);
    try {
      const message = await grantActions(id).revoke();
      if (message) setGrantError(message);
      await refreshGrants();
    } catch (err) {
      fail(err);
    } finally {
      setRevoking(null);
    }
  }

  async function run(name: string, action: () => Promise<ServerHealth>) {
    setBusy(name);
    setError(null);
    try {
      const next = await action();
      setServers((prev) => (prev ?? []).map((s) => (s.name === name ? next : s)));
    } catch (err) {
      fail(err);
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="stack detail">
      <button type="button" className="secondary back" onClick={onBack}>
        ← Roadmaps
      </button>
      <h2 className="page-title">Settings</h2>
      <p className="muted">MCP servers the tutor's agents can use. Turning one off drops its connection.</p>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {servers === null ? (
        <p className="muted">Loading…</p>
      ) : (
        <ul className="roadmaps">
          {servers.map((s) => (
            <ServerRow
              key={s.name}
              server={s}
              busy={busy === s.name}
              onToggle={() => void run(s.name, () => setServerEnabled(s.name, !s.enabled))}
              onCheck={() => void run(s.name, () => checkServer(s.name))}
            />
          ))}
        </ul>
      )}
      {grants !== null && (
        <section className="stack" aria-labelledby="mcp-clients">
          <h3 id="mcp-clients">Connected MCP clients</h3>
          <p className="muted">
            Apps you signed in to the tutor's MCP servers. Revoking one signs it out; it has to sign in again to
            reconnect.
          </p>
          {grantError && (
            <p className="error" role="alert">
              {grantError}
            </p>
          )}
          {grants === undefined ? (
            grantError ? null : <p className="muted">Loading…</p>
          ) : (
            <GrantsList grants={grants} busy={revoking} onRevoke={(id) => void revoke(id)} />
          )}
        </section>
      )}
    </section>
  );
}

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { ApiError, createRoadmap, getHealth, type Health, isAuthError, listRoadmaps, onDemoEnded, type Roadmap } from "./api";
import { DemoBannerLive, DemoMessageScreen } from "./DemoBanner";
import { redeemFromHash } from "./demo";
import { statusText } from "./format";
import { ConsentDialog } from "./ConsentDialog";
import { getLearnerSettings } from "./memoryApi";
import { Approvals } from "./Approvals";
import { listApprovals } from "./approvalsApi";
import { Memory } from "./Memory";
import { RoadmapDetail } from "./RoadmapDetail";
import { Settings } from "./Settings";

type HealthState = Health | "down" | null;

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : "Something went wrong.";
}

function HealthBadge({ health }: { health: HealthState }) {
  if (health === null) return <span className="badge" data-testid="health-badge">checking…</span>;
  const dbOk = health !== "down" && health.db === "ok";
  const provider = health === "down" ? "unknown" : health.llm_provider;
  return (
    <span className={`badge ${dbOk ? "badge-ok" : "badge-down"}`} data-testid="health-badge">
      <span className="dot" aria-hidden="true" />
      {provider} · db {dbOk ? "ok" : "down"}
    </span>
  );
}

function PasscodeScreen({
  initialError,
  onUnlocked,
}: {
  initialError: string | null;
  onUnlocked: (roadmaps: Roadmap[]) => void;
}) {
  const [code, setCodeInput] = useState("");
  const [error, setError] = useState<string | null>(initialError);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onUnlocked(await listRoadmaps(code.trim()));
    } catch (err) {
      setError(err instanceof ApiError && err.status === 401 ? "Incorrect passcode. Try again." : messageOf(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card passcode">
      <h2>Enter passcode</h2>
      <p className="muted">This instance is private. Enter the access passcode to continue.</p>
      <form onSubmit={submit} className="stack">
        <label className="field">
          <span>Passcode</span>
          <input
            type="password"
            autoComplete="current-password"
            autoFocus
            value={code}
            onChange={(e) => setCodeInput(e.target.value)}
            required
          />
        </label>
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <button type="submit" disabled={busy || !code.trim()}>
          Unlock
        </button>
      </form>
    </section>
  );
}

function CreateRoadmapForm({
  onCreated,
  onUnauthorized,
}: {
  onCreated: (r: Roadmap) => void;
  onUnauthorized: (err: ApiError) => void;
}) {
  const [slug, setSlug] = useState("");
  const [title, setTitle] = useState("");
  const [sourceText, setSourceText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onCreated(await createRoadmap({ slug, title, source_text: sourceText }));
      setSlug("");
      setTitle("");
      setSourceText("");
    } catch (err) {
      if (isAuthError(err)) onUnauthorized(err);
      else setError(messageOf(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="card stack" aria-labelledby="create-heading">
      <h2 id="create-heading">New roadmap</h2>
      <div className="row">
        <label className="field">
          <span>Slug</span>
          <input
            value={slug}
            onChange={(e) => setSlug(e.target.value)}
            placeholder="dsa-in-90-days"
            autoCapitalize="off"
            spellCheck={false}
            required
          />
        </label>
        <label className="field">
          <span>Title</span>
          <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="DSA in 90 days" required />
        </label>
      </div>
      <label className="field">
        <span>Paste your roadmap</span>
        <textarea
          value={sourceText}
          onChange={(e) => setSourceText(e.target.value)}
          rows={8}
          placeholder={"Week 1: arrays and hashing\nWeek 2: two pointers\n…"}
          required
        />
      </label>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <button type="submit" disabled={busy}>
        {busy ? "Creating…" : "Create roadmap"}
      </button>
    </form>
  );
}

// The open roadmap lives in the URL hash (#/roadmaps/<slug>), so reloads and the back button work without a router.
const SETTINGS_HASH = "#/settings";
const MEMORY_HASH = "#/memory";
const APPROVALS_HASH = "#/approvals";
const isMemoryHash = (h: string) => h === MEMORY_HASH || h === "#memory";
const ROUTE = /^#\/roadmaps\/([^/]+)$/;

function slugFromHash(): string | null {
  const m = ROUTE.exec(window.location.hash);
  if (!m) return null;
  try {
    return decodeURIComponent(m[1]);
  } catch {
    return null;
  }
}

function useSelectedSlug(): [string | null, (slug: string | null) => void] {
  const [slug, setSlug] = useState<string | null>(slugFromHash);
  useEffect(() => {
    const onHash = () => setSlug(slugFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const select = useCallback((next: string | null) => {
    window.location.hash = next ? `#/roadmaps/${encodeURIComponent(next)}` : "";
    setSlug(next);
  }, []);
  return [slug, select];
}

function RoadmapList({ roadmaps, onOpen }: { roadmaps: Roadmap[]; onOpen: (slug: string) => void }) {
  if (roadmaps.length === 0) return <p className="muted empty">No roadmaps yet. Paste one to get started.</p>;
  return (
    <ul className="roadmaps">
      {roadmaps.map((r) => (
        <li key={r.id} className="card roadmap">
          <div className="roadmap-main">
            <strong className="roadmap-title">{r.title}</strong>
            <code className="slug">{r.slug}</code>
          </div>
          <div className="roadmap-meta">
            <span className="status">{statusText(r.status)}</span>
            <time dateTime={r.created_at}>{new Date(r.created_at).toLocaleDateString()}</time>
            <button type="button" className="secondary small-button" onClick={() => onOpen(r.slug)}>
              Open
            </button>
          </div>
        </li>
      ))}
    </ul>
  );
}

// StrictMode runs effects twice in development; a ticket is single use, so redeem once and share the result.
let redeeming: ReturnType<typeof redeemFromHash> | null = null;

export function App() {
  const [health, setHealth] = useState<HealthState>(null);
  const [roadmaps, setRoadmaps] = useState<Roadmap[] | null>(null);
  // null: unlocked. Otherwise the passcode screen shows, with the lockout message for a 429.
  const [lock, setLock] = useState<{ error: string | null } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, select] = useSelectedSlug();
  const [onSettings, setOnSettings] = useState(() => window.location.hash === SETTINGS_HASH);
  const [onMemory, setOnMemory] = useState(() => isMemoryHash(window.location.hash));
  const [onApprovals, setOnApprovals] = useState(() => window.location.hash === APPROVALS_HASH);
  const [pendingCount, setPendingCount] = useState(0);
  const [askConsent, setAskConsent] = useState(false);
  const [ended, setEnded] = useState(false);
  // Set when the portfolio link was followed (even a failed one), before /api/health says so.
  const [redeemError, setRedeemError] = useState<string | null>(null);
  const [linkSeen, setLinkSeen] = useState(false);
  const demoMode = linkSeen || (health !== null && health !== "down" && health.demo_mode === true);
  const unlocked = roadmaps !== null && lock === null;
  // The nav's pending count: once on load, again on every hash change. A failure leaves the old count.
  const refreshCount = useCallback(() => {
    listApprovals({ limit: 1 }).then((p) => setPendingCount(p.pending_count), () => undefined);
  }, []);
  useEffect(() => {
    const onHash = () => {
      setOnSettings(window.location.hash === SETTINGS_HASH);
      setOnMemory(isMemoryHash(window.location.hash));
      setOnApprovals(window.location.hash === APPROVALS_HASH);
      refreshCount();
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, [refreshCount]);

  const endDemo = useCallback(() => setEnded(true), []);
  useEffect(() => onDemoEnded(endDemo), [endDemo]);

  const showPasscode = useCallback((err: ApiError) => {
    setLock({ error: err.status === 429 ? err.message : null });
  }, []);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      // A late success must not clear a passcode screen another request already raised; unlocking goes through
      // the passcode form's own handler.
      setRoadmaps(await listRoadmaps());
    } catch (err) {
      if (isAuthError(err)) showPasscode(err);
      else setLoadError(messageOf(err));
    }
  }, [showPasscode]);

  // First run: ask once either consent is still unanswered. Only after unlock, since the API needs the passcode.
  useEffect(() => {
    if (!unlocked) return;
    getLearnerSettings().then(
      (s) => setAskConsent(s.consent_personal === null || s.consent_raw_messages === null),
      () => undefined,
    );
  }, [unlocked]);

  useEffect(() => {
    if (unlocked) refreshCount();
  }, [unlocked, refreshCount]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      // A demo link signs in first, so the requests below already carry the pass.
      if (/^#demo=/.test(window.location.hash)) setLinkSeen(true);
      try {
        redeeming ??= redeemFromHash();
        await redeeming;
      } catch (err) {
        if (cancelled) return;
        setRedeemError(messageOf(err));
        return;
      }
      if (cancelled) return;
      getHealth().then(setHealth, () => setHealth("down"));
      void load();
    })();
    return () => {
      cancelled = true;
    };
  }, [load]);

  if (ended) {
    return (
      <main className="page">
        <DemoMessageScreen message="This demo has ended. Thanks for trying it!" />
      </main>
    );
  }
  if (redeemError !== null) {
    return (
      <main className="page">
        <DemoMessageScreen message={redeemError} />
      </main>
    );
  }

  return (
    <>
      <header className="topbar">
        <div className="brand">
          <span className="logo" aria-hidden="true">◆</span>
          <h1>Roadmap Tutor</h1>
        </div>
        <nav className="topnav" aria-label="Main">
          <a href="#">Roadmaps</a>
          <a href={APPROVALS_HASH}>Approvals{pendingCount > 0 ? ` (${pendingCount})` : ""}</a>
          <a href={MEMORY_HASH}>Memory &amp; privacy</a>
          <a href={SETTINGS_HASH}>Settings</a>
          <HealthBadge health={health} />
        </nav>
      </header>
      {demoMode && unlocked && <DemoBannerLive onEnded={endDemo} />}
      <main className="page">
        {lock && demoMode ? (
          <DemoMessageScreen message="Use the link from the portfolio to start a demo." />
        ) : lock && health === null ? (
          <p className="muted">Loading…</p>
        ) : lock ? (
          <PasscodeScreen
            initialError={lock.error}
            onUnlocked={(list) => {
              setRoadmaps(list);
              setLoadError(null);
              setLock(null);
            }}
          />
        ) : onApprovals ? (
          <Approvals
            roadmaps={roadmaps ?? []}
            onUnauthorized={showPasscode}
            onCount={setPendingCount}
            onBack={() => {
              window.location.hash = "";
            }}
          />
        ) : onMemory ? (
          <Memory
            onUnauthorized={showPasscode}
            onBack={() => {
              window.location.hash = "";
            }}
          />
        ) : onSettings ? (
          <Settings
            onUnauthorized={showPasscode}
            onBack={() => {
              window.location.hash = "";
            }}
          />
        ) : selected ? (
          <RoadmapDetail
            key={selected}
            slug={selected}
            onUnauthorized={showPasscode}
            onOpenRoadmap={select}
            onBack={() => {
              select(null);
              void load(); // statuses may have moved on
            }}
          />
        ) : (
          <>
            <h2 className="page-title">Roadmaps</h2>
            {loadError && (
              <p className="error" role="alert">
                {loadError}
              </p>
            )}
            <div className="layout">
              <section aria-label="Your roadmaps">
                {roadmaps === null ? <p className="muted">Loading…</p> : <RoadmapList roadmaps={roadmaps} onOpen={select} />}
              </section>
              <CreateRoadmapForm
                onCreated={(r) => setRoadmaps((prev) => [r, ...(prev ?? [])])}
                onUnauthorized={showPasscode}
              />
            </div>
          </>
        )}
      </main>
      {askConsent && unlocked && <ConsentDialog onSaved={() => setAskConsent(false)} onUnauthorized={showPasscode} />}
    </>
  );
}

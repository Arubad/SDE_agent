import { useState } from "react";
import { type ApiError, downloadFile, isAuthError, roadmapPath } from "./api";
import { rebuildNotes } from "./tutorApi";

/** What each export button does. Each returns the message to show (null when there is nothing to say);
 *  an auth error is rethrown for the caller to send to the passcode screen. */
export function exportActions(slug: string) {
  const run = async (task: () => Promise<string | null>): Promise<string | null> => {
    try {
      return await task();
    } catch (err) {
      if (isAuthError(err)) throw err;
      return err instanceof Error ? err.message : "Something went wrong.";
    }
  };
  const file = (rest: string, name: string) => run(async () => (await downloadFile(roadmapPath(slug, rest), name), null));
  return {
    calendar: () => file("/plan.ics", `${slug}-study-plan.ics`),
    zip: () => file("/notes.zip", `${slug}-notes.zip`),
    rebuild: () =>
      run(async () => {
        const { dir, skipped } = await rebuildNotes(slug);
        const left = skipped ? ` (${skipped} left alone because you edited them or they're yours)` : "";
        return `Notes written to ${dir}${left}`;
      }),
  };
}

/** A value tagged with the roadmap it belongs to; null for any other roadmap. */
export function forSlug<T>(tagged: { slug: string; value: T } | null, slug: string): T | null {
  return tagged && tagged.slug === slug ? tagged.value : null;
}

/** Calendar and notes downloads for the Tutor tab, and a rebuild of the notes folder on the server. */
export function Exports({ slug, onUnauthorized }: { slug: string; onUnauthorized: (err: ApiError) => void }) {
  // Both are tagged with the roadmap the action started for, so a request still running for another roadmap
  // neither disables these buttons nor shows its message here.
  const [busyFor, setBusyFor] = useState<{ slug: string; value: boolean } | null>(null);
  const [messageFor, setMessageFor] = useState<{ slug: string; value: { text: string; ok: boolean } } | null>(null);
  const busy = forSlug(busyFor, slug) ?? false;
  const message = forSlug(messageFor, slug);
  const actions = exportActions(slug);

  async function go(action: () => Promise<string | null>) {
    const started = slug;
    setBusyFor({ slug: started, value: true });
    setMessageFor(null);
    try {
      const text = await action();
      if (text) setMessageFor({ slug: started, value: { text, ok: text.startsWith("Notes written to ") } });
    } catch (err) {
      onUnauthorized(err as ApiError);
    } finally {
      setBusyFor((cur) => (cur && cur.slug === started ? null : cur));
    }
  }

  return (
    <section className="card stack" aria-label="Exports">
      <h3>Exports</h3>
      <div className="row">
        <button type="button" className="secondary" disabled={busy} onClick={() => go(actions.calendar)}>Download calendar (.ics)</button>
        <button type="button" className="secondary" disabled={busy} onClick={() => go(actions.zip)}>Download notes (.zip)</button>
        <button type="button" className="secondary" disabled={busy} onClick={() => go(actions.rebuild)}>Update notes folder</button>
      </div>
      <p className="muted small">
        If you edit an exported note, the exporter stops updating it and leaves it alone; delete it to get a fresh copy.
      </p>
      {message && (message.ok ? <p className="muted small" role="status">{message.text}</p> : <p className="error" role="alert">{message.text}</p>)}
    </section>
  );
}

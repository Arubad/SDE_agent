// Passcode storage. localStorage can be missing or throw (private mode, blocked site data),
// so every access is guarded and an in-memory copy keeps the session working.
// The demo pass lives in sessionStorage only (setCode with `session: true`), so it goes when the tab closes.
const KEY = "roadmap-tutor.access-code";

let memory: string | null = null;

export function getCode(): string | null {
  try {
    const stored = localStorage.getItem(KEY);
    if (stored !== null) return stored;
  } catch {
    // fall through to the session copy
  }
  try {
    const stored = sessionStorage.getItem(KEY);
    if (stored !== null) return stored;
  } catch {
    // fall through to the in-memory value
  }
  return memory;
}

export function setCode(code: string, opts: { session?: boolean } = {}): void {
  memory = code;
  try {
    (opts.session ? sessionStorage : localStorage).setItem(KEY, code);
  } catch {
    // in-memory value is enough for this session
  }
}

/** Drops the code from memory, localStorage and sessionStorage. */
export function clearCode(): void {
  memory = null;
  try {
    localStorage.removeItem(KEY);
  } catch {
    // nothing stored there to clear
  }
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // nothing stored there to clear
  }
}

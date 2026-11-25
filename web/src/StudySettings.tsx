import { type FormEvent, useEffect, useState } from "react";
import { type ApiError, isAuthError } from "./api";
import { getStudySettings, putStudySettings, type StudySettings as Settings, type StudySettingsInput } from "./tutorApi";

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

export interface FormValues {
  hours: string;
  minutes: string;
  days: number[];
  deadline: string;
  time: string;
  zone: string;
}

export function studySettingsBody(v: FormValues): StudySettingsInput {
  return {
    weekly_hours: v.hours.trim() === "" ? null : Number(v.hours),
    session_minutes: Number(v.minutes),
    study_days: v.days,
    deadline: v.deadline || null,
    study_time: v.time,
    timezone: v.zone,
  };
}

export function deviceTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

function supportedZones(): string[] {
  const intl = Intl as unknown as { supportedValuesOf?: (key: string) => string[] };
  try {
    return intl.supportedValuesOf?.("timeZone") ?? [];
  } catch {
    return [];
  }
}

/** The zone choices: every zone the browser knows, plus UTC, the stored zone and the device zone, which stay
 *  listed when `Intl.supportedValuesOf` is missing (old browsers) or leaves one out. */
export function zoneOptions(stored: string, device: string, supported: () => string[] = supportedZones): string[] {
  return [...new Set(["UTC", stored, device, ...supported()].filter(Boolean))].sort();
}

export function StudySettingsForm({
  stored,
  values,
  deviceZone,
  busy = false,
  error = null,
  saved = false,
  onChange = () => {},
  onSubmit = () => {},
}: {
  stored: Settings;
  values: FormValues;
  deviceZone: string;
  busy?: boolean;
  error?: string | null;
  saved?: boolean;
  onChange?: (patch: Partial<FormValues>) => void;
  onSubmit?: (e: FormEvent) => void;
}) {
  const { hours, minutes, days, deadline, time, zone } = values;
  return (
    <form className="stack" onSubmit={onSubmit}>
      <div className="row">
        <label className="field">
          <span>Weekly hours</span>
          <input type="number" step="0.5" min="0.5" max="80" value={hours} placeholder="Roadmap default" onChange={(e) => onChange({ hours: e.target.value })} />
          <span className="muted small">Using {stored.effective_weekly_hours} h/week. Leave blank for the roadmap's default.</span>
        </label>
        <label className="field">
          <span>Session minutes</span>
          <input type="number" min="15" max="240" value={minutes} onChange={(e) => onChange({ minutes: e.target.value })} required />
        </label>
      </div>
      <fieldset className="days">
        <legend>Study days</legend>
        {DAYS.map((d, i) => (
          <label key={d} className="toggle">
            <input
              type="checkbox"
              checked={days.includes(i)}
              onChange={(e) => onChange({ days: e.target.checked ? [...days, i].sort() : days.filter((x) => x !== i) })}
            />
            {d}
          </label>
        ))}
      </fieldset>
      <div className="row">
        <label className="field">
          <span>Study time</span>
          <input type="time" value={time} onChange={(e) => onChange({ time: e.target.value })} required />
        </label>
        <label className="field">
          <span>Time zone</span>
          <select value={zone} onChange={(e) => onChange({ zone: e.target.value })}>
            {zoneOptions(stored.timezone, deviceZone).map((z) => (
              <option key={z} value={z}>{z}</option>
            ))}
          </select>
          {zone !== deviceZone && (
            <button type="button" className="secondary small-button" onClick={() => onChange({ zone: deviceZone })}>
              Use this device's zone ({deviceZone})
            </button>
          )}
          <span className="muted small">Used for the calendar download.</span>
        </label>
      </div>
      <div className="row">
        <label className="field">
          <span>Deadline</span>
          <input type="date" value={deadline} onChange={(e) => onChange({ deadline: e.target.value })} />
        </label>
        {deadline && (
          <button type="button" className="secondary small-button" onClick={() => onChange({ deadline: "" })}>
            Clear deadline
          </button>
        )}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {saved && <p className="muted small" role="status">Saved.</p>}
      <button type="submit" disabled={busy}>{busy ? "Saving…" : "Save settings"}</button>
    </form>
  );
}

/** Collapsible study settings for the Tutor tab: weekly hours (blank = the roadmap's default), session length,
 *  study days, study time and zone (for the calendar) and an optional deadline. Server validation errors show inline. */
export function StudySettings({ slug, onUnauthorized }: { slug: string; onUnauthorized: (err: ApiError) => void }) {
  const [stored, setStored] = useState<Settings | null>(null);
  const [values, setValues] = useState<FormValues>({ hours: "", minutes: "", days: [], deadline: "", time: "19:00", zone: "UTC" });
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const deviceZone = deviceTimeZone();

  function show(s: Settings) {
    setStored(s);
    setValues({
      hours: s.weekly_hours === null ? "" : String(s.weekly_hours),
      minutes: String(s.session_minutes),
      days: s.study_days,
      deadline: s.deadline ?? "",
      time: s.study_time,
      zone: s.timezone,
    });
  }

  const fail = (err: unknown) => {
    if (isAuthError(err)) onUnauthorized(err);
    else setError(err instanceof Error ? err.message : "Something went wrong.");
  };

  useEffect(() => {
    let live = true;
    getStudySettings(slug)
      .then((s) => live && show(s))
      .catch((err: unknown) => live && fail(err));
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug]);

  async function save(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      show(await putStudySettings(slug, studySettingsBody(values)));
      setSaved(true);
    } catch (err) {
      fail(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="card study-settings">
      <summary>Study settings</summary>
      {stored && (
        <StudySettingsForm
          stored={stored}
          values={values}
          deviceZone={deviceZone}
          busy={busy}
          error={error}
          saved={saved}
          onChange={(patch) => setValues((v) => ({ ...v, ...patch }))}
          onSubmit={save}
        />
      )}
      {!stored && !error && <p className="muted">Loading…</p>}
      {!stored && error && <p className="error" role="alert">{error}</p>}
    </details>
  );
}

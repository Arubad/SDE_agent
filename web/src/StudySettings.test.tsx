import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StudySettingsForm, studySettingsBody, zoneOptions } from "./StudySettings";
import type { StudySettings } from "./tutorApi";

const stored: StudySettings = {
  weekly_hours: null,
  effective_weekly_hours: 6,
  session_minutes: 45,
  study_days: [0, 2],
  deadline: null,
  study_time: "19:00",
  timezone: "Asia/Kolkata",
};

afterEach(() => vi.unstubAllGlobals());

describe("studySettingsBody", () => {
  it("includes study_time and timezone alongside the other fields", () => {
    const body = studySettingsBody({ hours: "", minutes: "45", days: [0, 2], deadline: "", time: "07:30", zone: "Europe/Paris" });
    expect(body).toEqual({
      weekly_hours: null,
      session_minutes: 45,
      study_days: [0, 2],
      deadline: null,
      study_time: "07:30",
      timezone: "Europe/Paris",
    });
  });
});

describe("zoneOptions", () => {
  it("lists the stored and device zones when Intl.supportedValuesOf is missing", () => {
    vi.stubGlobal("Intl", { DateTimeFormat: Intl.DateTimeFormat });
    const zones = zoneOptions("Asia/Kolkata", "America/Denver");
    expect(zones).toContain("Asia/Kolkata");
    expect(zones).toContain("America/Denver");
    expect(zones).toContain("UTC");
  });

  it("merges them into the supported list without duplicates", () => {
    const zones = zoneOptions("Asia/Kolkata", "Asia/Kolkata", () => ["Europe/Paris", "Asia/Kolkata"]);
    expect(zones.filter((z) => z === "Asia/Kolkata")).toHaveLength(1);
    expect(zones).toContain("Europe/Paris");
  });
});

describe("StudySettingsForm", () => {
  it("renders a time input and a zone select with the stored zone selected", () => {
    const html = renderToStaticMarkup(
      <StudySettingsForm stored={stored} deviceZone="America/Denver" values={{ hours: "", minutes: "45", days: [0], deadline: "", time: "19:00", zone: "Asia/Kolkata" }} />,
    );
    expect(html).toContain('type="time"');
    expect(html).toContain('value="19:00"');
    expect(html).toMatch(/<option value="Asia\/Kolkata" selected/);
    expect(html).toContain('value="America/Denver"');
  });
});

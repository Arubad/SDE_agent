import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";

vi.mock("./api", async (orig) => ({ ...(await orig<typeof import("./api")>()), downloadFile: vi.fn() }));
vi.mock("./tutorApi", async (orig) => ({ ...(await orig<typeof import("./tutorApi")>()), rebuildNotes: vi.fn() }));

import { downloadFile } from "./api";
import { Exports, exportActions, forSlug } from "./Exports";
import { rebuildNotes } from "./tutorApi";

const download = vi.mocked(downloadFile);
const rebuild = vi.mocked(rebuildNotes);

beforeEach(() => vi.clearAllMocks());

describe("Exports", () => {
  it("renders the three buttons", () => {
    const html = renderToStaticMarkup(<Exports slug="k8s" onUnauthorized={() => {}} />);
    for (const label of ["Download calendar (.ics)", "Download notes (.zip)", "Update notes folder"]) expect(html).toContain(label);
  });

  it("downloads the calendar and the notes zip with their file names", async () => {
    const actions = exportActions("k8s");
    expect(await actions.calendar()).toBeNull();
    expect(download).toHaveBeenLastCalledWith("/api/roadmaps/k8s/plan.ics", "k8s-study-plan.ics");
    expect(await actions.zip()).toBeNull();
    expect(download).toHaveBeenLastCalledWith("/api/roadmaps/k8s/notes.zip", "k8s-notes.zip");
  });

  it("returns the API's message when the calendar 404s", async () => {
    download.mockRejectedValueOnce(new ApiError(404, "No active study plan yet. Start a tutor session to make one."));
    expect(await exportActions("k8s").calendar()).toBe("No active study plan yet. Start a tutor session to make one.");
  });

  it("reports the folder after rebuilding the notes", async () => {
    rebuild.mockResolvedValueOnce({ dir: "/notes/k8s", written: 3, removed: 0, skipped: 0 });
    expect(await exportActions("k8s").rebuild()).toBe("Notes written to /notes/k8s");
  });

  it("mentions the files it left alone, and keeps the plain text when there are none", async () => {
    rebuild.mockResolvedValueOnce({ dir: "/notes/k8s", written: 3, removed: 0, skipped: 2 });
    expect(await exportActions("k8s").rebuild()).toBe(
      "Notes written to /notes/k8s (2 left alone because you edited them or they're yours)",
    );
  });

  it("tells the learner that edited notes are left alone", () => {
    const html = renderToStaticMarkup(<Exports slug="k8s" onUnauthorized={() => {}} />);
    expect(html).toContain("If you edit an exported note, the exporter stops updating it and leaves it alone; delete it to get a fresh copy.");
  });

  it("returns the API's message when the rebuild fails", async () => {
    rebuild.mockRejectedValueOnce(new ApiError(503, "Couldn't write notes to /notes: PermissionError"));
    expect(await exportActions("k8s").rebuild()).toBe("Couldn't write notes to /notes: PermissionError");
  });

  it("passes auth errors to the caller instead of showing them", async () => {
    download.mockRejectedValueOnce(new ApiError(401, "Passcode needed."));
    await expect(exportActions("k8s").calendar()).rejects.toMatchObject({ status: 401 });
  });

  it("shows a message and busy state only for the roadmap they belong to", () => {
    const tagged = { slug: "a", value: { text: "done", ok: true } };
    expect(forSlug(tagged, "a")).toBe(tagged.value);
    expect(forSlug(tagged, "b")).toBeNull();
    expect(forSlug(null, "a")).toBeNull();
  });
});

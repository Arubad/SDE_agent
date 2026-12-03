import { describe, expect, it } from "vitest";
import { stageOf } from "./ingestStage";

const p = (status: string, jobs: Record<string, Record<string, number>> = {}) => ({ status, jobs });

describe("stageOf", () => {
  it("is plan with nothing in flight", () => {
    expect(stageOf(p("ingesting"))).toBe("plan");
    expect(stageOf(p("ingesting", { agent_plan: { running: 1 }, fetch_page: { done: 3 } }))).toBe("plan");
  });

  it("is fetch while any fetch-type job is queued or running", () => {
    for (const t of ["ingest_resource", "fetch_page", "expand_playlist", "video", "pdf", "github_repo"]) {
      expect(stageOf(p("ingesting", { [t]: { queued: 1 } }))).toBe("fetch");
      expect(stageOf(p("ingesting", { [t]: { running: 1 } }))).toBe("fetch");
    }
  });

  it("is embed when only chunk_embed is in flight", () => {
    expect(stageOf(p("ingesting", { chunk_embed: { running: 2 }, video: { done: 4 } }))).toBe("embed");
  });

  it("is embed while documents are summarised or re-checked", () => {
    for (const t of ["summarize_document", "recheck"]) {
      expect(stageOf(p("ingesting", { [t]: { queued: 1 }, fetch_page: { done: 3 } }))).toBe("embed");
      expect(stageOf(p("ingesting", { [t]: { running: 1 } }))).toBe("embed");
    }
    expect(stageOf(p("ingesting", { summarize_document: { running: 1 }, video: { queued: 1 } }))).toBe("fetch");
    expect(stageOf(p("ingesting", { recheck: { running: 1 }, agent_recover: { queued: 1 } }))).toBe("gaps");
  });

  it("stays in fetch while fetch jobs run beside chunk_embed", () => {
    expect(stageOf(p("ingesting", { chunk_embed: { running: 2 }, pdf: { queued: 1 } }))).toBe("fetch");
  });

  it("is gaps when finalizing or an agent_recover job is in flight", () => {
    expect(stageOf(p("finalizing"))).toBe("gaps");
    expect(stageOf(p("ingesting", { agent_recover: { queued: 1 } }))).toBe("gaps");
    expect(stageOf(p("ingesting", { agent_recover: { running: 1 }, chunk_embed: { running: 1 } }))).toBe("gaps");
  });

  it("is ready for every terminal status, and terminal wins over queued jobs", () => {
    for (const s of ["ready", "ready_with_gaps", "failed"]) {
      expect(stageOf(p(s))).toBe("ready");
      expect(stageOf(p(s, { video: { queued: 2 }, agent_recover: { running: 1 } }))).toBe("ready");
    }
  });
});

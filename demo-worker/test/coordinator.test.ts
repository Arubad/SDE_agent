import { describe, expect, it } from "vitest";
import { Coordinator } from "../src/coordinator";
import type { Notifier } from "../src/notifier";
import type { Env } from "../src/env";

function fakeState() {
  const store = new Map<string, unknown>();
  let chain: Promise<unknown> = Promise.resolve();
  const st = {
    alarm: null as number | null,
    store,
    blockConcurrencyWhile<T>(fn: () => Promise<T>): Promise<T> {
      const p = chain.then(fn);
      chain = p.then(() => undefined, () => undefined);
      return p;
    },
    storage: {
      async get(k: string) { await Promise.resolve(); return store.get(k); },
      async put(k: string, v: unknown) { await Promise.resolve(); store.set(k, structuredClone(v)); },
      async setAlarm(t: number) { st.alarm = t; },
      async deleteAlarm() { st.alarm = null; },
    },
  };
  return st;
}

function fakeNotifier(opts: { throwing?: boolean } = {}) {
  const calls: { fn: string; args: unknown[] }[] = [];
  let nextId = 100;
  const n: Notifier = {
    async send(text, o) {
      calls.push({ fn: "send", args: [text, o] });
      if (opts.throwing) throw new Error("telegram down");
      return nextId++;
    },
    async edit(id, text) {
      calls.push({ fn: "edit", args: [id, text] });
      if (opts.throwing) throw new Error("telegram down");
    },
  };
  return { n, calls };
}

function setup(opts: { throwing?: boolean } = {}) {
  const st = fakeState();
  const { n, calls } = fakeNotifier(opts);
  let now = 1_700_000_000_000;
  const c = new Coordinator(st as unknown as DurableObjectState, {} as Env, { makeNotifier: () => n, now: () => now });
  const cmd = async (op: string, args: Record<string, unknown> = {}) => {
    const res = await c.fetch(new Request("https://do/", { method: "POST", body: JSON.stringify({ op, args }) }));
    return (await res.json()) as Record<string, any>;
  };
  return { st, c, calls, cmd, advance: (ms: number) => { now += ms; } };
}
const LIVE = { url: "u", signinDeadline: "d", budgetUsd: 2 };

describe("Coordinator", () => {
  it("two requests race: one requested, one busy, one notify", async () => {
    const { cmd, calls } = setup();
    const [a, b] = await Promise.all([cmd("request", { visitor: "A" }), cmd("request", { visitor: "B" })]);
    expect([a.status, b.status].sort()).toEqual(["busy", "requested"]);
    const notifies = calls.filter((c) => c.fn === "send" && (c.args[1] as any).silent === false);
    expect(notifies).toHaveLength(1);
    expect(notifies[0].args[0]).toBe("Live demo request #1");
  });

  it("summary sends silently once, then edits the stored message", async () => {
    const { cmd, calls, st } = setup();
    await cmd("request", { visitor: "A" });
    const silent = calls.filter((c) => c.fn === "send" && (c.args[1] as any).silent === true);
    expect(silent).toHaveLength(1);
    expect((st.store.get("state") as any).tgMessageId).toBe(101);
    await cmd("live", LIVE);
    const edit = calls.find((c) => c.fn === "edit")!;
    expect(edit.args[0]).toBe(101);
    expect(edit.args[1]).toContain("Live demo request #1");
  });

  it("clears tgMessageId when back to idle, final summary edits the old message", async () => {
    const { cmd, calls, st } = setup();
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    await cmd("offline", { reason: "owner", spentUsd: 0.5, monthUsd: 1 });
    expect((st.store.get("state") as any).phase).toBe("idle");
    expect((st.store.get("state") as any).tgMessageId).toBeUndefined();
    const last = calls.filter((c) => c.fn === "edit").at(-1)!;
    expect(last.args[0]).toBe(101);
    expect(last.args[1]).toContain("demo ended: owner");
  });

  it("sets the alarm when not idle and deletes it when idle", async () => {
    const { cmd, st, advance } = setup();
    await cmd("request", { visitor: "A" });
    expect(st.alarm).toBe(1_700_000_000_000 + 60_000);
    advance(1000);
    await cmd("live", LIVE);
    expect(st.alarm).toBe(1_700_000_001_000 + 60_000);
    await cmd("offline", { reason: "owner", spentUsd: 0, monthUsd: 0 });
    expect(st.alarm).toBeNull();
  });

  it("alarm runs tick and re-arms", async () => {
    const { cmd, c, st, advance, calls } = setup();
    await cmd("request", { visitor: "A" });
    advance(60_000);
    await c.alarm();
    expect(st.alarm).toBe(1_700_000_000_000 + 120_000);
    advance(60_000);
    await c.alarm();
    expect((st.store.get("state") as any).phase).toBe("idle");
    expect(st.alarm).toBeNull();
    expect(calls.some((x) => x.args[0] === "Visitor left before the demo (#1)")).toBe(true);
  });

  it("a throwing notifier does not break the reply or state", async () => {
    const { cmd, st } = setup({ throwing: true });
    const r = await cmd("request", { visitor: "A" });
    expect(r.status).toBe("requested");
    expect((st.store.get("state") as any).phase).toBe("requested");
  });

  it("status gives url only to the requester", async () => {
    const { cmd } = setup();
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    expect((await cmd("status", { visitor: "A" })).url).toBe("u");
    expect(await cmd("status", { visitor: "B" })).toEqual({ status: "busy" });
  });

  it("owner calls are idempotent (R-P3-2)", async () => {
    const { cmd, calls, st } = setup();
    await cmd("offline", { reason: "owner", spentUsd: 0, monthUsd: 0 });
    await cmd("progress", { line: "x" });
    expect(calls).toHaveLength(0);
    expect((st.store.get("state") as any).phase).toBe("idle");
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    const before = calls.length;
    const linesBefore = (st.store.get("state") as any).lines.length;
    const r = await cmd("live", { ...LIVE, url: "u2" });
    expect(r.ok).toBe(true);
    expect(calls.length).toBe(before);
    expect((st.store.get("state") as any).lines.length).toBe(linesBefore);
    expect((st.store.get("state") as any).url).toBe("u2");
  });

  it("caps stored lines at 200", async () => {
    const { cmd, st } = setup();
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    for (let i = 0; i < 230; i++) await cmd("progress", { line: `l${i}` });
    expect((st.store.get("state") as any).lines).toHaveLength(200);
  });

  it("rejects unknown ops with 400", async () => {
    const { c } = setup();
    const res = await c.fetch(new Request("https://do/", { method: "POST", body: JSON.stringify({ op: "nope" }) }));
    expect(res.status).toBe(400);
  });
});

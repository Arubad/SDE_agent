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
      async delete(k: string | string[]) { await Promise.resolve(); for (const x of [k].flat()) store.delete(x); },
      async list(o: { prefix?: string } = {}) {
        await Promise.resolve();
        return new Map([...store].filter(([k]) => !o.prefix || k.startsWith(o.prefix)).map(([k, v]) => [k, structuredClone(v)]));
      },
      async setAlarm(t: number) { st.alarm = t; },
      async getAlarm() { return st.alarm; },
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
    await c.settled(); // replies don't wait for Telegram; let queued effects finish before asserting on them
    return (await res.json()) as Record<string, any>;
  };
  const advance = (ms: number) => { now += ms; };
  // Fires the alarm like a real DO: the schedule is cleared when it fires.
  const fire = async () => { st.alarm = null; await c.alarm(); await c.settled(); };
  // Drive time forward in steps, firing the alarm whenever it is due, calling poll() each step.
  const drive = async (ms: number, step: number, poll?: () => Promise<unknown>) => {
    const end = now + ms;
    while (now < end) {
      advance(step);
      if (st.alarm !== null && now >= st.alarm) await fire();
      if (poll) await poll();
    }
  };
  return { st, c, calls, cmd, advance, fire, drive, elapsed: () => now - 1_700_000_000_000 };
}
const LIVE = { url: "u", signinDeadline: "d", budgetUsd: 2 };

describe("Coordinator", () => {
  it("two requests race: one requested, one busy, one notify", async () => {
    const { cmd, calls, st } = setup();
    const [a, b] = await Promise.all([cmd("request", { visitor: "A" }), cmd("request", { visitor: "B" })]);
    expect([a.status, b.status].sort()).toEqual(["busy", "requested"]);
    const winner = a.status === "requested" ? "A" : "B";
    expect(st.store.get("state")).toMatchObject({ visitor: winner, requestNo: 1, demoNo: 1 });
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
    expect(st.alarm).toBe(1_700_000_000_000 + 60_000); // not pushed back by later commands
    await cmd("offline", { reason: "owner", spentUsd: 0, monthUsd: 0 });
    expect(st.alarm).toBeNull();
  });

  it("alarm runs tick and re-arms", async () => {
    const { cmd, st, advance, fire, calls } = setup();
    await cmd("request", { visitor: "A" });
    advance(60_000);
    await fire();
    expect(st.alarm).toBe(1_700_000_000_000 + 120_000);
    advance(60_000);
    await fire();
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
    expect(st.store.get("state")).toBeUndefined();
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

  it("another visitor polling every 10 s doesn't stop abandonment at 2-3 min", async () => {
    const { cmd, st, drive, calls } = setup();
    await cmd("request", { visitor: "A" });
    await drive(3 * 60_000, 10_000, () => cmd("status", { visitor: "B" }));
    expect((st.store.get("state") as any).phase).toBe("idle");
    expect(calls.some((x) => x.args[0] === "Visitor left before the demo (#1)")).toBe(true);
  });

  it("the requester polling every 30 s still expires at 30-31 min", async () => {
    const { cmd, st, drive } = setup();
    await cmd("request", { visitor: "A" });
    await drive(29 * 60_000, 30_000, () => cmd("status", { visitor: "A" }));
    expect((st.store.get("state") as any).phase).toBe("requested");
    await drive(2 * 60_000, 30_000, () => cmd("status", { visitor: "A" }));
    expect((st.store.get("state") as any).phase).toBe("idle");
  });

  it("live clears at 60-61 min while polled", async () => {
    const { cmd, st, drive } = setup();
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    const poll = () => Promise.all([cmd("status", { visitor: "A" }), cmd("status", { visitor: "B" })]);
    await drive(59 * 60_000, 10_000, poll);
    expect((st.store.get("state") as any).phase).toBe("live");
    await drive(3 * 60_000, 10_000, poll);
    expect((st.store.get("state") as any).phase).toBe("idle");
  });

  it("skips storage writes for unchanged transitions", async () => {
    const { cmd, st } = setup();
    let puts = 0;
    const orig = st.storage.put;
    st.storage.put = async (k, v) => { puts++; return orig(k, v); };
    await cmd("status", { visitor: "B" });
    await cmd("progress", { line: "x" });
    expect(puts).toBe(0);
    await cmd("request", { visitor: "A" });
    const after = puts;
    await cmd("status", { visitor: "B" });
    expect(puts).toBe(after);
  });

  it("validates input with 400 and leaves state alone", async () => {
    const { c, st } = setup();
    const post = (body: unknown) => c.fetch(new Request("https://do/", { method: "POST", body: JSON.stringify(body) })).then((r) => r.status);
    expect(await post({ op: "request", args: {} })).toBe(400);
    expect(await post({ op: "request", args: { visitor: "" } })).toBe(400);
    expect(await post({ op: "request", args: { visitor: 5 } })).toBe(400);
    expect(await post({ op: "status", args: { visitor: 5 } })).toBe(400);
    expect(await post({ op: "event", args: { visitor: "", type: "video_started" } })).toBe(400);
    for (const type of [undefined, "nope", "constructor", "toString", "__proto__", 3]) {
      expect(await post({ op: "event", args: { visitor: "A", type } })).toBe(400);
    }
    expect(await post({ op: "status", args: {} })).toBe(200);
    expect(st.store.size).toBe(0);
  });

  it("a queued summary from a previous demo cannot attach to or edit the next demo's message (R-P3-8)", async () => {
    const { cmd, st, calls } = setup();
    await cmd("request", { visitor: "A" });
    await cmd("live", LIVE);
    await cmd("offline", { reason: "owner", spentUsd: 0, monthUsd: 0 });
    await cmd("request", { visitor: "B" });
    const s = st.store.get("state") as any;
    expect(s).toMatchObject({ demoNo: 2, requestNo: 2, tgMessageId: 103 });
    const silent = calls.filter((c) => c.fn === "send" && (c.args[1] as any).silent === true);
    expect(silent).toHaveLength(2);
  });
  it("offline while requested keeps the waiting visitor: summary edit, no buzz (R-P3-20)", async () => {
    const { cmd, calls, st } = setup();
    await cmd("request", { visitor: "A" });
    const n = calls.length;
    await cmd("offline", { reason: "error", spentUsd: 0, monthUsd: 0 });
    expect(st.store.get("state")).toMatchObject({ phase: "requested", visitor: "A", tgMessageId: 101 });
    expect(calls.slice(n)).toEqual([{ fn: "edit", args: [101, expect.stringContaining("./demo stopped before going live (error)")] }]);
    expect(st.alarm).not.toBeNull();
    await cmd("live", LIVE);
    expect((await cmd("status", { visitor: "A" })).status).toBe("live");
  });

  it("a visitor joining a live demo buzzes the owner with a new number (R-P3-24)", async () => {
    const { cmd, calls } = setup();
    await cmd("live", LIVE);
    expect((await cmd("status", { visitor: "B" })).status).toBe("open");
    const r = await cmd("request", { visitor: "B" });
    expect(r).toMatchObject({ status: "live", url: "u" });
    expect(calls.filter((c) => c.fn === "send" && (c.args[1] as any).silent === false).map((c) => c.args[0]))
      .toEqual(["Visitor arrived (#1); demo already live"]);
  });

  it("visitor left: the buzz and a final summary edit (R-P3-26)", async () => {
    const { cmd, calls, advance, fire } = setup();
    await cmd("request", { visitor: "A" });
    advance(2 * 60_000);
    await fire();
    expect(calls.at(-2)).toEqual({ fn: "send", args: ["Visitor left before the demo (#1)", { silent: false }] });
    expect(calls.at(-1)).toEqual({ fn: "edit", args: [101, expect.stringMatching(/visitor left before the demo$/)] });
  });
});

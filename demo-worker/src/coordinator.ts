import type { Env } from "./env";
import * as m from "./machine";
import type { Effect, Result, State } from "./machine";
import { noopNotifier, type Notifier } from "./notifier";
import { formatSummary } from "./summary";

const KEY = "state";
const ALARM_MS = 60_000;

export type CoordinatorOptions = { makeNotifier?: (env: Env) => Notifier; now?: () => number };
type Command = { op?: string; args?: Record<string, any> };

export class Coordinator {
  private effectChain: Promise<void> = Promise.resolve();
  private clock: () => number;

  constructor(private state: DurableObjectState, private env: Env, private opts: CoordinatorOptions = {}) {
    this.clock = opts.now ?? Date.now;
  }

  protected makeNotifier(env: Env): Notifier {
    return this.opts.makeNotifier ? this.opts.makeNotifier(env) : noopNotifier;
  }

  async fetch(request: Request): Promise<Response> {
    let cmd: Command;
    try { cmd = (await request.json()) as Command; } catch { return json({ error: "bad json" }, 400); }
    const a = cmd.args ?? {};
    const badVisitor = (required: boolean) =>
      a.visitor === undefined ? required : typeof a.visitor !== "string" || a.visitor === "";
    let fn: (s: State, now: number) => Result;
    switch (cmd.op) {
      case "request": if (badVisitor(true)) return json({ error: "bad visitor" }, 400); fn = (s, n) => m.request(s, n, String(a.visitor)); break;
      case "status": if (badVisitor(false)) return json({ error: "bad visitor" }, 400); fn = (s, n) => m.status(s, n, a.visitor === undefined ? undefined : String(a.visitor)); break;
      case "event":
        if (badVisitor(true)) return json({ error: "bad visitor" }, 400);
        if (typeof a.type !== "string" || !Object.hasOwn(m.EVENT_TEXT, a.type)) return json({ error: "bad event type" }, 400);
        fn = (s, n) => m.event(s, n, String(a.visitor), a.type); break;
      case "live": fn = (s, n) => m.live(s, n, { url: a.url, signinDeadline: a.signinDeadline, budgetUsd: a.budgetUsd }); break;
      case "progress": fn = (s, n) => m.progress(s, n, String(a.line)); break;
      case "offline": fn = (s, n) => m.offline(s, n, { reason: String(a.reason), spentUsd: Number(a.spentUsd), monthUsd: Number(a.monthUsd) }); break;
      default: return json({ error: "unknown op" }, 400);
    }
    return json(await this.run(fn));
  }

  async alarm(): Promise<void> {
    await this.run(m.tick);
  }

  private async run(fn: (s: State, now: number) => Result): Promise<m.Reply> {
    const result = await this.state.blockConcurrencyWhile(async () => {
      const now = this.clock();
      const s = ((await this.state.storage.get<State>(KEY)) ?? m.initialState());
      const r = fn(s, now);
      const changed = JSON.stringify(r.state) !== JSON.stringify(s);
      if (changed) await this.state.storage.put(KEY, r.state);
      if (r.state.phase === "idle") {
        if (changed) await this.state.storage.deleteAlarm();
      } else if ((await this.state.storage.getAlarm()) === null) {
        // Only arm when none is scheduled: re-arming on every poll would push tick out forever.
        await this.state.storage.setAlarm(now + ALARM_MS);
      }
      return r;
    });
    if (result.effects.length) {
      // Serialised so two quick summaries can't both send a first message.
      const p = this.effectChain.then(() => this.runEffects(result));
      this.effectChain = p;
      await p;
    }
    return result.reply;
  }

  private async runEffects(r: Result): Promise<void> {
    let notifier: Notifier;
    try { notifier = this.makeNotifier(this.env); } catch (e) { console.error("notifier init failed", e); return; }
    const snap = r.snapshot ?? r.state;
    for (const e of r.effects) {
      try { await this.runEffect(notifier, e, snap, r.snapshot !== undefined); }
      catch (err) { console.error("effect failed", e.kind, err); }
    }
  }

  private async runEffect(n: Notifier, e: Effect, snap: State, ended: boolean): Promise<void> {
    if (e.kind === "notify") { await n.send(e.text, { silent: false }); return; }
    const text = formatSummary(snap);
    let id = snap.tgMessageId;
    if (!ended) {
      const cur = await this.state.storage.get<State>(KEY);
      if (!cur || cur.demoNo !== snap.demoNo || cur.phase === "idle") return; // stale: that demo is over
      id = cur.tgMessageId;
    }
    if (id !== undefined) { await n.edit(id, text); return; }
    const sent = await n.send(text, { silent: true });
    if (sent === null || ended) return;
    await this.state.blockConcurrencyWhile(async () => {
      const cur = await this.state.storage.get<State>(KEY);
      if (cur && cur.demoNo === snap.demoNo && cur.phase !== "idle" && cur.tgMessageId === undefined) {
        await this.state.storage.put(KEY, { ...cur, tgMessageId: sent });
      }
    });
  }
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

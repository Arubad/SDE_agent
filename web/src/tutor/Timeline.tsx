import { ExternalLink } from "../ExternalLink";
import { cacheHitRate, costText, lanes, spanDetails, tokenText, type Span, type TurnTrace, waterfall } from "./chat";

function toolLanes(t: TurnTrace) {
  const tools = t.spans.filter((s) => s.kind === "tool");
  return { tools, lanes: lanes(tools) };
}

/** "error" or "refused" for a span that failed or whose tool call the policy refused; null otherwise. */
function problem(s: Span): string | null {
  if (s.status && s.status !== "ok") return s.status;
  return s.refused === true ? "refused" : null;
}

/** The turn's spans as a waterfall: one row per span, a bar on the turn's time axis, its attributes on expand. */
function TraceView({ t }: { t: TurnTrace }) {
  return (
    <div className="stack small">
      <p className="trace-head">
        <strong>Trace</strong>
        {t.phoenix_url && <ExternalLink url={t.phoenix_url} label="Open in Phoenix" />}
      </p>
      <ul className="waterfall" aria-label="Trace">
        {waterfall(t).map(({ span, leftPct, widthPct }, i) => {
          const bad = problem(span);
          const details = spanDetails(span);
          return (
            <li key={i} className={bad ? "wf-row wf-bad" : "wf-row"}>
              <details>
                <summary>
                  <span className="wf-label">
                    <span className="badge">{span.kind}</span> {span.name}
                  </span>
                  <span className="wf-track" aria-hidden="true">
                    <span className={`wf-bar wf-${span.kind}`} style={{ left: `${leftPct}%`, width: `${widthPct}%` }} />
                  </span>
                  <span className="wf-ms">
                    {span.duration_ms} ms{bad ? ` · ${bad}` : ""}
                  </span>
                </summary>
                {details.length > 0 ? (
                  <dl className="wf-attrs">
                    {details.map(([k, v]) => (
                      <div key={k}>
                        <dt>{k}</dt>
                        <dd>{v}</dd>
                      </div>
                    ))}
                  </dl>
                ) : (
                  <p className="muted">No attributes recorded.</p>
                )}
              </details>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** One row per turn, newest first, collapsed to its totals; expanded it lists the nodes and tool-call lanes. */
export function Timeline({ turns }: { turns: TurnTrace[] }) {
  if (turns.length === 0) return null;
  return (
    <section className="card stack timeline" aria-label="Agent timeline">
      <h3>Agent timeline</h3>
      {[...turns].reverse().map((t, i) => {
        const nodes = t.spans.filter((s) => s.kind === "node").map((s) => s.name.replace(/^node:/, ""));
        const { tools, lanes: rows } = toolLanes(t);
        return (
          <details key={`${t.trace_id}-${turns.length - i}`} className="turn">
            <summary>
              <span>Turn {turns.length - i}</span>
              <span className="badge">{t.total_ms} ms</span>
              <span className="badge">{t.llm_calls} LLM</span>
              <span className="badge">{tokenText(t)}</span>
              <span className="badge">{costText(t.cost_usd)}</span>
              <span className="badge">cache {Math.round(cacheHitRate(t) * 100)}%</span>
            </summary>
            <div className="stack small">
              <p>
                <strong>Nodes: </strong>
                {nodes.length > 0 ? nodes.join(" → ") : <span className="muted">none</span>}
              </p>
              <div>
                <strong>Tool calls</strong>
                {rows.length === 0 && <span className="muted"> none</span>}
                {rows.map((lane, li) => (
                  <ul key={li} className="lane" aria-label={`Lane ${li + 1}`}>
                    {lane.map((si) => (
                      <li key={si} className="badge">
                        {tools[si].name.replace(/^mcp:/, "")} · {tools[si].duration_ms} ms
                        {tools[si].status && tools[si].status !== "ok" ? ` · ${tools[si].status}` : ""}
                      </li>
                    ))}
                  </ul>
                ))}
              </div>
              <TraceView t={t} />
            </div>
          </details>
        );
      })}
    </section>
  );
}

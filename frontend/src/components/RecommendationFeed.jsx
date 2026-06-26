import { useState } from "react";
import { streamSSE, tokenizeCitations } from "../api.js";

export default function RecommendationFeed({ recs }) {
  return (
    <div className="panel">
      <div className="panel-head">
        <h2>Ranked Actions — act now</h2>
        {recs && <span className="badge">{recs.open_event_count} open</span>}
      </div>
      <div className="rec-list">
        {!recs && <div className="muted">connecting to live feed…</div>}
        {recs && recs.recommendations.length === 0 && (
          <div className="muted">no open issues</div>
        )}
        {recs &&
          recs.recommendations.map((r) => <RecCard key={r.event_id} rec={r} />)}
      </div>
    </div>
  );
}

function RecCard({ rec }) {
  const [text, setText] = useState("");
  const [meta, setMeta] = useState(null);
  const [done, setDone] = useState(null);
  const [busy, setBusy] = useState(false);

  async function explain() {
    setBusy(true);
    setText("");
    setMeta(null);
    setDone(null);
    try {
      await streamSSE("/agent/explain", { recommendation: rec }, (ev) => {
        if (ev.type === "meta") setMeta(ev);
        else if (ev.type === "delta") setText((t) => t + ev.text);
        else if (ev.type === "done") setDone(ev);
      });
    } catch (e) {
      setText("explanation failed: " + e.message);
    }
    setBusy(false);
  }

  return (
    <div className="rec-card">
      <div className="rec-top">
        <span className={`rank u-${rec.urgency}`}>#{rec.rank}</span>
        <span className={`urg u-${rec.urgency}`}>{rec.urgency}</span>
        <span className="etype">{rec.event_type.replace(/_/g, " ")}</span>
        <span className="machine">
          {rec.machine_id || rec.line_id || "plant"}
        </span>
        <span className="score">{rec.score}</span>
      </div>
      <Factors f={rec.factors} />
      <div className="reason">{rec.reason}</div>
      <button className="explain-btn" onClick={explain} disabled={busy}>
        {busy ? "explaining…" : "Why this? (LLM)"}
      </button>
      {meta?.cited_docs?.length > 0 && (
        <div className="cited">
          SOPs: {meta.cited_docs.join(", ")} {meta.cached ? "(cached)" : ""}
        </div>
      )}
      {text && <Cited text={text} />}
      {done && (
        <div className="llm-latency">
          TTFT {done.latency_ms.time_to_first_token}ms · total{" "}
          {done.latency_ms.total_latency}ms
          {done.usage?.output_tokens ? ` · ${done.usage.output_tokens} tok` : ""}
        </div>
      )}
    </div>
  );
}

function Factors({ f }) {
  if (!f) return null;
  return (
    <div className="factors">
      <span title="urgency weight">U {f.urgency_weight}</span>
      <span title="impact score">I {f.impact_score}</span>
      <span title="technician fit">F {f.technician_fit}</span>
      <span title="recency bonus">R {f.recency_bonus}</span>
    </div>
  );
}

// Renders text with [event:..] / [machine:..] / [doc:..] citations highlighted.
export function Cited({ text }) {
  return (
    <div className="cited-text">
      {tokenizeCitations(text).map((p, i) =>
        p.t === "text" ? (
          <span key={i}>{p.v}</span>
        ) : (
          <span key={i} className={`cite cite-${p.kind}`}>
            {p.v}
          </span>
        )
      )}
    </div>
  );
}

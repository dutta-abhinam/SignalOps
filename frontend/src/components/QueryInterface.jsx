import { useState } from "react";
import { streamSSE } from "../api.js";
import { Cited } from "./RecommendationFeed.jsx";

const SAMPLES = [
  "Show critical temperature alerts and what to do about them",
  "Which machines have unresolved quality flags?",
  "Is any spare part below its reorder threshold?",
];

export default function QueryInterface({ onRetrieval }) {
  const [q, setQ] = useState("");
  const [text, setText] = useState("");
  const [meta, setMeta] = useState(null);
  const [done, setDone] = useState(null);
  const [busy, setBusy] = useState(false);

  async function ask(question) {
    const query = (question ?? q).trim();
    if (!query || busy) return;
    setBusy(true);
    setText("");
    setMeta(null);
    setDone(null);
    try {
      await streamSSE("/agent/query", { q: query }, (ev) => {
        if (ev.type === "meta") {
          setMeta(ev);
          if (ev.retrieval_ms != null) onRetrieval(ev.retrieval_ms);
        } else if (ev.type === "delta") {
          setText((t) => t + ev.text);
        } else if (ev.type === "done") {
          setDone(ev);
        }
      });
    } catch (e) {
      setText("query failed: " + e.message);
    }
    setBusy(false);
  }

  return (
    <div className="panel query">
      <div className="panel-head">
        <h2>Ask the Copilot</h2>
      </div>
      <form
        className="query-form"
        onSubmit={(e) => {
          e.preventDefault();
          ask();
        }}
      >
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Ask about current plant state…"
        />
        <button disabled={busy}>{busy ? "…" : "Ask"}</button>
      </form>
      <div className="samples">
        {SAMPLES.map((s) => (
          <button
            key={s}
            className="sample"
            onClick={() => {
              setQ(s);
              ask(s);
            }}
          >
            {s}
          </button>
        ))}
      </div>
      {meta && (
        <div className="cited">
          {meta.cited_docs?.length ? "SOPs: " + meta.cited_docs.join(", ") + " · " : ""}
          {meta.retrieval_ms != null && `retrieval ${meta.retrieval_ms}ms`}
        </div>
      )}
      {text && <Cited text={text} />}
      {done && (
        <div className="llm-latency">
          retrieval {done.latency_ms.retrieval_ms}ms · TTFT{" "}
          {done.latency_ms.time_to_first_token}ms · total{" "}
          {done.latency_ms.total_latency}ms
        </div>
      )}
    </div>
  );
}

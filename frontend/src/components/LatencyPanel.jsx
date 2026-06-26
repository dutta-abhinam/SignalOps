// Visible performance indicator — the assignment requires this on the dashboard.
export default function LatencyPanel({ recMs, retrievalMs }) {
  return (
    <div className="latency">
      <Metric label="Recommendation" value={recMs} target={100} />
      <Metric label="Retrieval" value={retrievalMs} />
    </div>
  );
}

function Metric({ label, value, target }) {
  const over = value != null && target != null && value > target;
  return (
    <div className="metric">
      <div className="metric-label">{label}</div>
      <div className={"metric-value" + (over ? " over" : "")}>
        {value != null ? value.toFixed(1) : "—"}
        <span className="unit">ms</span>
      </div>
      {target != null && (
        <div className="metric-target">target &lt; {target}ms</div>
      )}
    </div>
  );
}

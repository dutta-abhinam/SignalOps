export default function EventTimeline({ events }) {
  return (
    <div className="panel timeline">
      <div className="panel-head">
        <h2>Event Timeline</h2>
        <span className="badge">{events.length}</span>
      </div>
      <div className="event-list">
        {events.length === 0 && (
          <div className="muted">waiting for the live event stream…</div>
        )}
        {events.map((e, i) => (
          <EventRow key={(e.event_id || "") + i} e={e} />
        ))}
      </div>
    </div>
  );
}

function EventRow({ e }) {
  const t = e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : "";
  const text =
    e.message ||
    e.description ||
    e.inspection_comment ||
    e.part_name ||
    e.name ||
    "";
  return (
    <div className="event-row">
      <span className="ev-time">{t}</span>
      <span className={`ev-type t-${e.event_type}`}>
        {(e.event_type || "").replace(/_/g, " ")}
      </span>
      <span className="ev-machine">
        {e.machine_id || e.line_id || e.technician_id || ""}
      </span>
      <span className="ev-text">{text}</span>
    </div>
  );
}

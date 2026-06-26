import { useEffect, useState } from "react";
import { WS_BASE } from "./api.js";
import RecommendationFeed from "./components/RecommendationFeed.jsx";
import EventTimeline from "./components/EventTimeline.jsx";
import QueryInterface from "./components/QueryInterface.jsx";
import LatencyPanel from "./components/LatencyPanel.jsx";

export default function App() {
  const [recs, setRecs] = useState(null);
  const [events, setEvents] = useState([]);
  const [recMs, setRecMs] = useState(null);
  const [retrievalMs, setRetrievalMs] = useState(null);
  const [recConn, setRecConn] = useState(false);

  // Live ranked recommendations.
  useEffect(() => {
    const ws = new WebSocket(`${WS_BASE}/ws/recommendations`);
    ws.onopen = () => setRecConn(true);
    ws.onclose = () => setRecConn(false);
    ws.onmessage = (e) => {
      try {
        const data = JSON.parse(e.data);
        setRecs(data);
        if (data.latency_ms?.total != null) setRecMs(data.latency_ms.total);
      } catch {
        /* ignore */
      }
    };
    return () => ws.close();
  }, []);

  // Live event timeline.
  useEffect(() => {
    const ws = new WebSocket(`${WS_BASE}/ws/events`);
    ws.onmessage = (e) => {
      try {
        const ev = JSON.parse(e.data);
        setEvents((prev) => [ev, ...prev].slice(0, 200));
      } catch {
        /* ignore */
      }
    };
    return () => ws.close();
  }, []);

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <h1>Nexusolve</h1>
          <span className="sub">Manufacturing Operations Copilot</span>
          <span className={"dot " + (recConn ? "live" : "off")}>
            {recConn ? "live" : "offline"}
          </span>
        </div>
        <LatencyPanel recMs={recMs} retrievalMs={retrievalMs} />
      </header>

      <main className="grid">
        <section className="col">
          <RecommendationFeed recs={recs} />
        </section>
        <section className="col">
          <QueryInterface onRetrieval={setRetrievalMs} />
          <EventTimeline events={events} />
        </section>
      </main>
    </div>
  );
}

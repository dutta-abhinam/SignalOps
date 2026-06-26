// Backend connection + streaming helpers.
// VITE_BACKEND_URL: full backend URL for split deploys (default localhost:8000),
// or empty string to use the page's own origin (single-origin / reverse-proxy
// deploys). Derives ws:// vs wss:// correctly for HTTPS.
const RAW = import.meta.env.VITE_BACKEND_URL;
export const BACKEND = RAW === undefined ? "http://localhost:8000" : RAW;

function deriveWsBase() {
  if (BACKEND) return BACKEND.replace(/^http/, "ws");
  // Same-origin: build from the page location.
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}`;
}
export const WS_BASE = deriveWsBase();

// POST a JSON body and stream back Server-Sent-Event `data:` JSON objects.
// `onEvent(obj)` is called for each parsed event.
export async function streamSSE(path, body, onEvent) {
  const resp = await fetch(BACKEND + path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok || !resp.body) {
    throw new Error(`request failed: ${resp.status}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const line = chunk.split("\n").find((l) => l.startsWith("data:"));
      if (line) {
        try {
          onEvent(JSON.parse(line.slice(5).trim()));
        } catch {
          /* ignore malformed frame */
        }
      }
    }
  }
}

// Split text into nodes, marking [event:..] / [machine:..] / [doc:..] citations.
export function tokenizeCitations(text) {
  const parts = [];
  const re = /\[(event|machine|doc):[^\]]+\]/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parts.push({ t: "text", v: text.slice(last, m.index) });
    parts.push({ t: "cite", kind: m[1], v: m[0] });
    last = re.lastIndex;
  }
  if (last < text.length) parts.push({ t: "text", v: text.slice(last) });
  return parts;
}

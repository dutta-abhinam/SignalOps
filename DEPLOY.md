# Deploying Nexusolve to a public URL

The whole stack is Dockerized, so the simplest persistent deploy is a single
small cloud VM running `docker compose`. ~$5–10/mo (Hetzner CX22, DigitalOcean
basic droplet, or an AWS `t3.small`). Steps below assume Ubuntu 22.04+.

## 1. Provision a VM and install Docker
```bash
ssh root@<VM_IP>
curl -fsSL https://get.docker.com | sh        # installs Docker + Compose plugin
```
Open inbound ports **8000** (backend/API) and **5173** (dashboard) in the
provider firewall / security group. (Datastore ports 5432/6379/6333 should stay
closed — only the backend needs them, over the internal Docker network.)

## 2. Get the code and point the dashboard at the public backend
```bash
git clone https://github.com/<you>/nexusolve-copilot.git
cd nexusolve-copilot
```
The dashboard talks to the backend from the **user's browser**, so it must use
the VM's public address, not `localhost`. Edit `docker-compose.yml` →
`frontend.environment`:
```yaml
    environment:
      VITE_BACKEND_URL: http://<VM_IP>:8000
```
CORS is already `allow-all` on the backend, so no other change is needed.

*(Optional)* live LLM instead of mock — create `.env` next to the compose file:
```
ANTHROPIC_API_KEY=sk-ant-...
```

## 3. Launch
```bash
docker compose up -d --build
```
Demo URL: **http://<VM_IP>:5173** · API docs: **http://<VM_IP>:8000/docs**

Verify: `docker compose ps` (all healthy) and `curl http://<VM_IP>:8000/health`.

---

## Optional: clean single domain + HTTPS

The quick path above serves over plain HTTP on two ports — fine for a demo. For
a single `https://your-domain` URL:

1. Point a domain's A record at `<VM_IP>`.
2. Build the **production frontend** (static assets, not the dev server):
   ```bash
   docker build -f frontend/Dockerfile.prod \
     --build-arg VITE_BACKEND_URL=https://your-domain/api \
     -t nexusolve-frontend-prod frontend/
   ```
3. Put a reverse proxy (Caddy is easiest — automatic HTTPS) in front, routing
   `/` → the frontend container and `/api/*` + `/ws/*` → `backend:8000`. With
   `VITE_BACKEND_URL` set to the same origin (or empty for same-origin), the app
   uses `wss://` automatically (`frontend/src/api.js` derives it).

A minimal `Caddyfile`:
```
your-domain {
    handle_path /api/* { reverse_proxy backend:8000 }
    handle /ws/*       { reverse_proxy backend:8000 }
    handle             { reverse_proxy frontend-prod:80 }
}
```

---

## Notes
- The generator container runs automatically and starts streaming once the
  backend is healthy — the demo populates itself with no manual steps.
- Expected latency on a Linux VM matches the **in-network** figures in
  `docs/ARCHITECTURE.md` (the Windows Docker port-proxy tax does not apply).
- First `docker compose up --build` is slow (image pulls + two Python builds +
  the Node build); subsequent `docker compose up -d` is fast.

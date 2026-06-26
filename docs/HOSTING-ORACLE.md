# Hosting on Oracle Cloud "Always Free" (free, 24/7)

Oracle's **Always Free** tier includes an **Ampere A1 (ARM)** VM with up to
4 OCPU / 24 GB RAM — more than enough to run the entire `docker compose` stack
unchanged, persistently, at no cost. The signup card is for identity
verification only; Always Free resources never incur charges.

> Your Docker images are all multi-arch, so they build and run on ARM:
> `python:3.11-slim`, `node:20-alpine`, `postgres`, `redis`, `qdrant/qdrant`,
> and `onnxruntime`/`fastembed` (aarch64 wheels) all support arm64.

---

## Part A — Create the account and VM (Oracle Console)

1. **Sign up** at <https://www.oracle.com/cloud/free/>. Pick a **home region**
   near you (e.g. India South (Hyderabad) / India West (Mumbai)). Verify email +
   card.
2. **Create the instance:** Console → **Compute → Instances → Create instance**.
   - **Image:** Canonical **Ubuntu 22.04**.
   - **Shape:** click *Change shape* → **Ampere** → `VM.Standard.A1.Flex` →
     set **2 OCPU / 12 GB** (well within the always-free 4 OCPU / 24 GB).
   - **SSH keys:** *Generate a key pair* and **download the private key**
     (e.g. `oracle.key`), or paste your own public key.
   - Leave networking default (it creates a VCN + public subnet). **Create**.
   - When it's running, copy the **Public IP address**.

> ⚠️ **"Out of host capacity" on A1?** A1 ARM is popular and sometimes
> unavailable in a region. If creation fails, retry (often works within a
> day), pick a different availability domain, or try another nearby region.
> If A1 is persistently unavailable, fall back to Hugging Face Spaces — ask me.

3. **Open the ports in the VCN (layer 1 of 2):**
   Console → **Networking → Virtual Cloud Networks →** your VCN → **Security
   Lists →** *Default Security List* → **Add Ingress Rules**, add two:
   - Source `0.0.0.0/0`, IP Protocol **TCP**, Destination Port **8000**
   - Source `0.0.0.0/0`, IP Protocol **TCP**, Destination Port **5173**
   (Port 22 / SSH is already open.)

---

## Part B — Configure the server (SSH)

From your machine:
```bash
chmod 600 oracle.key          # (Git Bash / WSL) protect the key
ssh -i oracle.key ubuntu@<PUBLIC_IP>
```

**Open the ports in the OS firewall (layer 2 of 2 — the classic Oracle gotcha).**
Oracle's Ubuntu image ships iptables rules that DROP everything except SSH:
```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8000 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 5173 -j ACCEPT
sudo netfilter-persistent save
```

**Install Docker:**
```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu
exit                          # log out and back in so the group applies
ssh -i oracle.key ubuntu@<PUBLIC_IP>
```

---

## Part C — Deploy

```bash
git clone https://github.com/dutta-abhinam/SignalOps.git
cd SignalOps
```

**Point the dashboard at the server's public IP** (the browser talks to the
backend directly). Edit `docker-compose.yml` → `frontend.environment`:
```yaml
    environment:
      VITE_BACKEND_URL: http://<PUBLIC_IP>:8000
```
(`nano docker-compose.yml`, change the line, Ctrl-O Enter Ctrl-X.)

**(Optional) live LLM** instead of the mock:
```bash
echo "ANTHROPIC_API_KEY=sk-ant-..." > .env
```

**Launch:**
```bash
docker compose up -d --build
```
First build is slow on ARM (compiles wheels, bakes the embedding model) — give
it ~10–15 min. Then:

| What | URL |
|---|---|
| **Demo (submit this)** | `http://<PUBLIC_IP>:5173` |
| API docs | `http://<PUBLIC_IP>:8000/docs` |
| Health | `http://<PUBLIC_IP>:8000/health` |

Verify: `docker compose ps` (all healthy) and
`curl http://localhost:8000/health` on the box.

---

## Notes
- The generator starts automatically once the backend is healthy, so the demo
  populates itself — the evaluator sees live recommendations with no manual step.
- Latency on this Linux VM matches the **in-network** figures in
  `ARCHITECTURE.md` (no Windows Docker-proxy tax).
- To redeploy after a code change: `git pull && docker compose up -d --build`.
- Keep it running: Always Free instances don't time out, but don't *stop* the
  instance in the console or the URL goes down.
- **Optional HTTPS / single clean URL:** add Caddy in front (auto-TLS) per the
  "single domain + HTTPS" section in `DEPLOY.md`.

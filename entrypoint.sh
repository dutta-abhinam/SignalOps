#!/usr/bin/env bash
# Start Postgres + Redis + Qdrant, then the generator, then the FastAPI backend
# (foreground) which also serves the built dashboard. All in one container, all
# as the non-root user, for Hugging Face Spaces.
set -e

PGBIN="$(ls -d /usr/lib/postgresql/*/bin | head -n1)"
export PATH="$PGBIN:$PATH"
PGDATA=/data/pg

wait_for() {  # wait_for <name> <command...>
  local name="$1"; shift
  for _ in $(seq 1 120); do
    if "$@" >/dev/null 2>&1; then echo "[entrypoint] $name ready"; return 0; fi
    sleep 0.5
  done
  echo "[entrypoint] WARNING: $name not ready after 60s"; return 1
}

echo "[entrypoint] starting Postgres…"
if [ ! -s "$PGDATA/PG_VERSION" ]; then
  initdb -D "$PGDATA" -U nexus --auth=trust --encoding=UTF8 --locale=C >/dev/null
fi
# unix_socket_directories must be writable by UID 1000 (HF runtime) — /var/run/postgresql is not.
pg_ctl -D "$PGDATA" \
  -o "-p 5432 -c listen_addresses=localhost -c unix_socket_directories=/tmp" \
  -l "$PGDATA/server.log" -w start
wait_for "postgres" pg_isready -h localhost -p 5432 -U nexus
psql -h localhost -U nexus -d postgres -tc \
  "SELECT 1 FROM pg_database WHERE datname='nexusolve'" | grep -q 1 \
  || createdb -h localhost -U nexus nexusolve

echo "[entrypoint] starting Redis…"
redis-server --daemonize yes --dir /data/redis --save "" --appendonly no >/dev/null

echo "[entrypoint] starting Qdrant…"
QDRANT__STORAGE__STORAGE_PATH=/data/qdrant/storage \
QDRANT__SERVICE__HTTP_PORT=6333 \
  qdrant > /data/qdrant/qdrant.log 2>&1 &
wait_for "qdrant" curl -sf http://localhost:6333/readyz

echo "[entrypoint] starting event generator…"
BACKEND_URL=http://localhost:7860 MIN_INTERVAL=0.5 MAX_INTERVAL=3.0 \
  python /app/generator/stream.py &

echo "[entrypoint] starting backend on :7860…"
exec uvicorn main:app --host 0.0.0.0 --port 7860 --workers "${WEB_CONCURRENCY:-2}"

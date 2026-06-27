# All-in-one image for Hugging Face Spaces (Docker SDK).
# Bundles Postgres + Qdrant + Redis + the FastAPI backend (serving the built
# React dashboard) + the event generator, started by entrypoint.sh on port 7860.
# Runs fully as a non-root user (UID 1000), which HF Spaces requires.

# ---- Stage 1: build the React dashboard (same-origin: empty backend URL) ----
FROM node:20-alpine AS frontend
WORKDIR /fe
COPY frontend/package.json ./
RUN npm install
COPY frontend/ ./
ENV VITE_BACKEND_URL=""
RUN npm run build      # -> /fe/dist

# ---- Stage 2: runtime with all services ----
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        postgresql postgresql-contrib redis-server curl ca-certificates tar \
    && rm -rf /var/lib/apt/lists/*

# Qdrant single binary (glibc build matches python:slim/debian).
ARG QDRANT_VERSION=1.12.1
RUN curl -fsSL "https://github.com/qdrant/qdrant/releases/download/v${QDRANT_VERSION}/qdrant-x86_64-unknown-linux-gnu.tar.gz" \
      -o /tmp/qdrant.tar.gz \
    && tar -xzf /tmp/qdrant.tar.gz -C /usr/local/bin \
    && rm /tmp/qdrant.tar.gz \
    && chmod +x /usr/local/bin/qdrant

# Python deps + bake the embedding model into the image (no runtime download).
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5')"

# App code + built frontend + entrypoint.
COPY backend/ /app/backend/
COPY generator/ /app/generator/
COPY docs/ /app/docs/
COPY --from=frontend /fe/dist /app/frontend_dist
COPY entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

# Non-root user (UID 1000) owns code, baked model cache, and the data dirs.
RUN useradd -m -u 1000 user \
    && mkdir -p /data/pg /data/qdrant /data/redis \
    && chown -R user:user /data /app \
    && cp -r /root/.cache /home/user/.cache 2>/dev/null || true \
    && chown -R user:user /home/user/.cache 2>/dev/null || true

USER user
WORKDIR /app/backend
ENV HOME=/home/user \
    DOCS_DIR=/app/docs \
    FRONTEND_DIST=/app/frontend_dist \
    DATABASE_URL=postgresql://nexus:nexus@localhost:5432/nexusolve \
    REDIS_URL=redis://localhost:6379/0 \
    QDRANT_URL=http://localhost:6333 \
    WEB_CONCURRENCY=2

EXPOSE 7860
CMD ["/app/entrypoint.sh"]

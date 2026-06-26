FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Multiple workers remove head-of-line queueing under concurrent load. All state
# lives in Redis/Postgres/Qdrant, so workers are stateless and safe to scale.
# Shell form so ${WEB_CONCURRENCY} expands at runtime (defaults to 4).
CMD uvicorn main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY:-4}

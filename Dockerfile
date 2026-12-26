# Stage "app": used by docker-compose, one container per service.
FROM python:3.12-slim AS app
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Bake the embedding model into the image so the first request never waits for a download.
ENV FASTEMBED_CACHE_PATH=/models
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/all-MiniLM-L6-v2')"
COPY tomato ./tomato
# Every service uses this same image; docker-compose picks the command.
CMD ["uvicorn", "tomato.gateway:app", "--host", "0.0.0.0", "--port", "8000"]

# Last stage, so it is what a plain "docker build" makes: everything in one container, for free hosting.
# Postgres lives outside (DATABASE_URL). Redis runs inside; losing its memory on a restart is acceptable,
# because monthly spend is rebuilt from the traces in Postgres.
FROM app AS free
RUN apt-get update && apt-get install -y --no-install-recommends redis-server && rm -rf /var/lib/apt/lists/*
ENV REDIS_URL=redis://localhost:6379/0
# Not a secret: the public test login from the README. A JUDGE_PASSWORD set on the host replaces it.
ENV JUDGE_PASSWORD=all-aboard-2026
CMD redis-server --save "" --maxmemory 40mb --daemonize yes >/dev/null && \
    GATEWAY_URL=http://localhost:${PORT:-10000}/v1 exec uvicorn tomato.all_in_one:app --host 0.0.0.0 --port ${PORT:-10000} --no-access-log

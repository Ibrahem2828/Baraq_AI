FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl libpq5 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml requirements.txt README_AR.md ./
COPY app ./app
COPY config ./config
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
RUN pip install --upgrade pip && pip install .

RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /app
# Shared Prometheus multiprocess directory (see app/core/metrics_runtime.py). Created
# here, owned by appuser, so a named volume mounted on it inherits that ownership.
RUN mkdir -p /var/run/prometheus_multiproc && chown appuser:appuser /var/run/prometheus_multiproc
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/ai/v1/health/live || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1", "--no-server-header"]

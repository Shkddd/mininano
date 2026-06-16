FROM python:3.11-slim AS builder

WORKDIR /app
COPY pyproject.toml .
RUN pip install --no-cache-dir build && python -m build --wheel

FROM python:3.11-slim
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl

# 可选 AIOHTTP for SQLite async
RUN pip install --no-cache-dir aiosqlite

COPY config.yaml /app/config.yaml
RUN mkdir -p /app/data/logs

EXPOSE 8000

CMD ["python", "-m", "safenano.main", "serve"]

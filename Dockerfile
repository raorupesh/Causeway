# syntax=docker/dockerfile:1

# -- dashboard ---------------------------------------------------------------
FROM node:22-slim AS frontend
WORKDIR /app/frontend
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# -- API + pipeline ----------------------------------------------------------
FROM python:3.12-slim AS app
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH=/app/.venv/bin:$PATH
WORKDIR /app

# Dependencies first so code changes don't reinstall them. The demo group
# (OpenTelemetry SDK) lets the same image run the trace emitter.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --group demo --no-install-project
COPY src/ ./src/
RUN uv sync --locked --no-dev --group demo --no-editable

COPY --from=frontend /app/frontend/dist ./frontend/dist

RUN useradd --create-home --uid 10001 causeway && mkdir /data && chown causeway /data
USER causeway

ENV CAUSEWAY_DB=/data/causeway.db \
    CAUSEWAY_FRONTEND_DIST=/app/frontend/dist \
    PORT=8000
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health', timeout=4)"

CMD ["sh", "-c", "exec uvicorn causeway.api.main:app --host 0.0.0.0 --port ${PORT}"]

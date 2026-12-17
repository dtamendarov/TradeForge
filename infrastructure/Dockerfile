FROM node:22-bookworm-slim AS analysis
WORKDIR /analysis
COPY infrastructure/analysis/package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-python-downloads
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
COPY packages packages
COPY adapters adapters
COPY apps apps

COPY --from=analysis /usr/local/bin/node /usr/local/bin/node
COPY --from=analysis /analysis infrastructure/analysis
COPY docs docs
COPY examples examples

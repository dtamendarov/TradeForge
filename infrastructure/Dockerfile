FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-python-downloads
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
COPY packages packages
COPY adapters adapters
COPY apps apps

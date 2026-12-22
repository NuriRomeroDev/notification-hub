FROM python:3.14-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
RUN useradd --no-create-home hub

FROM base AS tests
RUN uv sync --frozen --no-install-project
COPY . .
USER hub
ENV COVERAGE_FILE=/tmp/.coverage
CMD ["pytest", "-p", "no:cacheprovider", "--cov"]

FROM base AS app
COPY notification_hub ./notification_hub
USER hub
CMD ["uvicorn", "--factory", "notification_hub.entrypoints.api:create_app", "--host", "0.0.0.0", "--no-access-log"]

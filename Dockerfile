# syntax=docker/dockerfile:1
# Videx server image (docs/DEPLOYMENT.md "Docker"). Build from the repository root:
#   docker build -t videx-server .

ARG PYTHON_VERSION=3.15

FROM ghcr.io/astral-sh/uv:0.12.13 AS uv

# ---------------------------------------------------------------- build: locked virtualenv
FROM python:${PYTHON_VERSION}-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app
WORKDIR /src

# Third-party dependencies first, so source edits do not invalidate this layer. Every workspace
# member's pyproject.toml is needed for uv to check the lockfile.
COPY pyproject.toml uv.lock ./
COPY packages/contracts/pyproject.toml packages/contracts/
COPY packages/server/pyproject.toml packages/server/
COPY packages/collector/pyproject.toml packages/collector/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package videx-server

# The server and contracts packages, installed (not editable) into /app.
COPY packages/contracts packages/contracts
COPY packages/server packages/server
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package videx-server

# ---------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim

# Fixed IDs so a bind-mounted data directory can be chowned on the host.
RUN groupadd --system --gid 10001 videx \
    && useradd --system --uid 10001 --gid videx --no-create-home --home-dir /data videx \
    && install -d -o videx -g videx -m 700 /data

COPY --from=build /app /app

ENV PATH=/app/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    VIDEX_HOST=0.0.0.0 \
    VIDEX_PORT=8000 \
    VIDEX_DATABASE=/data/videx.sqlite3

USER videx
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('VIDEX_PORT', '8000'), timeout=4)" || exit 1

CMD ["videx-server"]

# syntax=docker/dockerfile:1
# Dev image of the Celery worker (docker-compose.dev.yml, service celery). Only the tools and
# the Python dependencies: the clone is mounted on /app, so the worker runs the working-tree
# code and writes var/ of the clone, like `make run`. Restart it after a code change
# (`make worker-restart`); a dependency change is synced at start.

ARG PYTHON_IMAGE=python:3.14-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.10.0

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE}

# Same tools as the production image: skopeo for registry pulls, git and openssh-client
# for the Git repository.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates git openssh-client skopeo; \
    rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /usr/local/bin/uv
# The virtual environment lives outside /app: the .venv of the clone is a macOS one.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

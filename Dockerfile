# syntax=docker/dockerfile:1
# NetStudio production image. One image runs the web server
# (gunicorn), the Celery worker and Celery beat; deploy/entrypoint.sh prepares the database.
#
#   docker build -t netstudio:<version> .
#
# Stages: the daemon binaries (Go, cross-compiled on the build machine), the Python virtual
# environment (uv), then the runtime image on python:3.14-slim, non-root.

ARG PYTHON_IMAGE=python:3.14-slim-trixie
ARG GO_IMAGE=golang:1.26-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.10.0

FROM ${UV_IMAGE} AS uv

# --- Daemon binaries: linux/amd64 and linux/arm64, version = NetStudio version -------------
FROM --platform=$BUILDPLATFORM ${GO_IMAGE} AS daemon
WORKDIR /src/daemon
COPY daemon/ ./
COPY pyproject.toml /src/pyproject.toml
# The build of the daemon version (`0.1.0+<build>`): .git is not in the build context, so
# `make image` passes the git short sha (`--build-arg DAEMON_BUILD=...`); "dev" otherwise.
ARG DAEMON_BUILD=dev
# Same flags as `make daemon-dist`: static, stripped, version from pyproject.toml plus the build,
# written to version.txt next to the binaries (the build NetStudio serves). The module
# and build caches (about 2.5 GB with containerlab) are emptied in the same step, after each
# architecture, so that they never stay in a layer or a cache mount of the build machine.
RUN set -eu; \
    version="$(sed -n 's/^version = "\(.*\)"/\1/p' /src/pyproject.toml | head -1)"; \
    test -n "$version"; \
    version="$version+$DAEMON_BUILD"; \
    mkdir -p /out; \
    echo "$version" > /out/version.txt; \
    for arch in amd64 arm64; do \
        GOOS=linux GOARCH="$arch" CGO_ENABLED=0 go build -trimpath \
            -ldflags "-s -w -X netstudio/daemon/internal/version.Daemon=$version" \
            -o "/out/netstudio-daemon-linux-$arch" ./cmd/netstudio-daemon; \
        go clean -cache; \
    done; \
    go clean -modcache; \
    ls -l /out

# --- Python dependencies (uv sync --frozen --no-dev) ---------------------------------------
FROM ${PYTHON_IMAGE} AS venv
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

# --- Runtime -------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}

# skopeo for registry pulls, git and openssh-client for the Git repository.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates git openssh-client skopeo; \
    rm -rf /var/lib/apt/lists/*

# Non-root user; the data folders exist with its ownership, so that a new named volume
# mounted on one of them starts writable by it.
# /srv/agent (the folder of the daemon binaries in earlier versions) links to /srv/daemon, for a
# server whose .env still sets AGENT_DIST_DIR=/srv/agent.
RUN set -eu; \
    groupadd --system --gid 1000 netstudio; \
    useradd --system --uid 1000 --gid netstudio --home-dir /app --shell /usr/sbin/nologin \
        netstudio; \
    mkdir -p /srv/images /srv/git /srv/static /srv/media /srv/captures /srv/node-configs \
        /srv/gateway /srv/daemon; \
    chown netstudio:netstudio /srv/images /srv/git /srv/static /srv/media /srv/captures \
        /srv/node-configs /srv/gateway; \
    ln -s /srv/daemon /srv/agent

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    IMAGE_STORE=/srv/images \
    GIT_WORKDIR=/srv/git \
    STATIC_ROOT=/srv/static \
    MEDIA_ROOT=/srv/media \
    CAPTURE_ROOT=/srv/captures \
    NODE_CONFIG_ROOT=/srv/node-configs \
    DAEMON_DIST_DIR=/srv/daemon

COPY --from=venv /opt/venv /opt/venv
COPY --from=daemon /out/ /srv/daemon/
WORKDIR /app
# The source the server needs: daemon/install/ is read by /install/, pyproject.toml
# gives the server version (daemon API headers, install script).
COPY manage.py pyproject.toml LICENSE NOTICE ./
COPY config/ config/
COPY apps/ apps/
COPY static/ static/
COPY daemon/install/ daemon/install/
# The MCP resource netstudio://docs/user-guide.
COPY guides/user-guide.md guides/
COPY deploy/entrypoint.sh deploy/gunicorn.conf.py deploy/healthcheck.py deploy/

USER netstudio
EXPOSE 8000
ENTRYPOINT ["deploy/entrypoint.sh"]
CMD ["gunicorn", "--config", "deploy/gunicorn.conf.py", "config.wsgi:application"]

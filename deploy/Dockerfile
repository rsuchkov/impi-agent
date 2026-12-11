# syntax=docker/dockerfile:1
# impi engine image: Python 3.13 (engine) + Node 22 (the runtimes: pi, and the
# Claude Code ACP adapter) + the pi
# CLI, installed from the workspace sources. Built locally by the installer
# (`compose build impi`); context = repo root.
#
# Node comes as a binary copy from the official image — both bases are Debian
# bookworm, so the glibc matches. If the copy trick ever breaks, fall back to
# the nodesource apt repository.

# Base images pinned by manifest-list digest: a tag moves, a digest does not.
# To bump: `skopeo inspect --raw docker://<image:tag> | sha256sum` and paste
# the digest here (the same three in Dockerfile.agent and Dockerfile.ward).
FROM docker.io/library/node:22-bookworm-slim@sha256:43ac6c60b8f89723f746e8a92ce91abd5017e627ce1ddfe4238355d3a30b772c AS node

FROM docker.io/library/python:3.13-slim-bookworm@sha256:5024f48ba9441d4b13a95d3945abc6365538e3a31109833367a1923523c6efed

COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 /uv /uvx /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates procps \
      ripgrep \
 && rm -rf /var/lib/apt/lists/*

# fd for pi's `find` tool, from its release rather than Debian: bookworm ships
# 8.6, and pi passes flags (`--no-require-git`) that arrived later, so its
# `find` failed on every call. Pinned by version and checksum; pi would
# download it itself, but PI_OFFLINE forbids that, and a binary fetched at run
# time is not one the image vouches for.
ARG FD_VERSION=10.5.0
ARG FD_SHA256_AMD64=761c72dc8e120d85b22292063be8a796e2eeb20eb3e4f38b8fa2343ccf3514a7
ARG FD_SHA256_ARM64=d76c4317f7d5dba69f8a2a15856c90c777e7f0dd4e85f0de8c76de6992c374d4
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x86_64; sum="$FD_SHA256_AMD64" ;; \
      arm64) arch=aarch64; sum="$FD_SHA256_ARM64" ;; \
      *) echo "no fd build pinned for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    name="fd-v${FD_VERSION}-${arch}-unknown-linux-musl"; \
    python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], "/tmp/fd.tgz")' \
      "https://github.com/sharkdp/fd/releases/download/v${FD_VERSION}/${name}.tar.gz"; \
    echo "${sum}  /tmp/fd.tgz" | sha256sum -c -; \
    tar -xzf /tmp/fd.tgz -C /tmp "${name}/fd"; \
    install -m 0755 "/tmp/${name}/fd" /usr/local/bin/fd; \
    rm -rf /tmp/fd.tgz "/tmp/${name}"

# The pi coding agent — the engine spawns it per turn (PI_BIN) — and the browser
# tool an agent runs (it attaches to a Chrome in another container, so no
# browser binaries are installed here; `playwright install` is never called).
# The browser tool is in 0.1.x and its command surface has moved between
# releases, so its bump re-reads the web-browsing skill.
# The pi coding agent and the browser tool, from a lockfile: deploy/pi/package.json
# pins the versions, package-lock.json pins every dependency with its integrity
# hash, and `npm ci` refuses a mismatch between the two. Install scripts are
# not run — neither package needs them, and a package that did would be
# running code at build time that nobody reviewed. Telemetry is answered
# here, once, for the install and for every run. Bump: edit the version in
# deploy/pi/package.json, then `make pi-lock`, then rebuild.
ENV PI_TELEMETRY=0
COPY deploy/pi/package.json deploy/pi/package-lock.json /opt/pi/
RUN cd /opt/pi \
 && npm ci --ignore-scripts --omit=dev --no-audit --no-fund \
 && npm cache clean --force \
 && ln -s /opt/pi/node_modules/.bin/pi /usr/local/bin/pi \
 && ln -s /opt/pi/node_modules/.bin/playwright-cli /usr/local/bin/playwright-cli

# The Claude Code ACP adapter — the engine runs an agent whose runtime.kind is
# claude on it (CLAUDE_ACP_BIN) — from its own lockfile, the same way. Its SDK
# brings Claude Code itself as a native binary in a platform package, an
# OPTIONAL dependency (so no --omit=optional here: the adapter would start and
# find nothing to run); that binary is also what `impi runtime login` runs.
# Installed unconditionally: one image, and `impi agent add --runtime claude`
# works out of the box. Telemetry is answered once more, for its processes.
# Bump: edit the version in deploy/acp/package.json, then `make acp-lock`,
# then rebuild.
ENV DISABLE_TELEMETRY=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
COPY deploy/acp/package.json deploy/acp/package-lock.json /opt/acp/
RUN cd /opt/acp \
 && npm ci --ignore-scripts --omit=dev --no-audit --no-fund \
 && npm cache clean --force \
 && ln -s /opt/acp/node_modules/.bin/claude-agent-acp /usr/local/bin/claude-agent-acp

# Match the host user so bind-mounted conf/ and agents/ writes stay owned by
# the operator (rootful docker; rootless podman adds userns keep-id on top).
# Either id may already belong to a group/user of the base image — macOS gid 20
# (staff) is Debian's `dialout` — so create only what is missing and address the
# account numerically from here on, since its NAME may not be `impi`.
ARG IMPI_UID=1000
ARG IMPI_GID=1000
RUN set -eu; \
    getent group "${IMPI_GID}" >/dev/null || groupadd -g "${IMPI_GID}" impi; \
    getent passwd "${IMPI_UID}" >/dev/null \
      || useradd -M -u "${IMPI_UID}" -g "${IMPI_GID}" -d /home/impi -s /bin/bash impi

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PYTHON_DOWNLOADS=never

# Dependency layer first (cached until the lock changes), sources second.
COPY pyproject.toml uv.lock .python-version ./
COPY packages/crucible/pyproject.toml packages/crucible/
COPY packages/impi/pyproject.toml packages/impi/
# `--extra mongo` brings the second inventory backend. A few hundred kilobytes,
# paid once here so that choosing MongoDB is a setting an operator flips rather
# than an image they rebuild. `--extra connections` (cryptography, for the
# accounts people connect) and `--extra otel` (the trace exporter, for a
# collector named in TELEMETRY_OTLP_ENDPOINT) are there for the same reason.
# The secret tool ships here because agents run it — `secret-exec` has to be on
# their PATH, and `ward-admin` is how an operator drives the broker from this
# side. The BROKER is deliberately not installed: naming the packages is what
# keeps its Vault adapter and its certificate authority out of this image.
COPY packages/wardline/pyproject.toml packages/wardline/
COPY packages/ward/pyproject.toml packages/ward/
# Extras beyond the fixed ones above, as space-separated words, each becoming
# `--extra <word>`. Empty by default: an extra that is a choice rather than a
# setting stays out of the image until an overlay asks for it —
# compose.postgres.yaml sets `postgres` (asyncpg) here.
ARG IMPI_EXTRAS=""
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace \
        --package impi --extra mongo --extra connections --extra otel --package wardline \
        $(for extra in $IMPI_EXTRAS; do printf ' --extra %s' "$extra"; done)
COPY packages/crucible/ packages/crucible/
COPY packages/impi/ packages/impi/
COPY packages/wardline/ packages/wardline/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package impi --extra mongo --extra connections --extra otel --package wardline \
        $(for extra in $IMPI_EXTRAS; do printf ' --extra %s' "$extra"; done)
# The engine's own support agent reads these at runtime ($IMPI_ROOT/docs) — they
# are part of what it knows, so they ship with it.
COPY docs/ docs/

# Container-fixed paths; the actual content arrives via volumes/bind mounts.
# HOME is pinned rather than inherited from the account: pi's home is bound
# from the host at /home/impi/.pi, and a pre-existing uid would bring its own.
ENV PATH=/app/.venv/bin:$PATH \
    HOME=/home/impi \
    DOTENV_PATH=/app/conf/.env \
    AGENTS_PATH=/app/agents \
    SKILLS_PATH=/app/skills \
    DATA_DIR=/app/data \
    IMPI_ROOT=/app \
    PI_BIN=pi
# Every path a named volume lands on has to exist HERE, owned by this user. A
# volume takes its owner from the image directory it is first mounted on, and one
# mounted where the image made nothing belongs to root — which a process running
# as ${IMPI_UID} cannot write. `/app/files` is the per-agent file root and
# `/app/migrate` is where `impi agent migrate` mounts the volume it is filling;
# both were missing, and rootless podman hid it by mapping the owner anyway.
RUN mkdir -p /app/data /app/conf /app/agents /app/skills /app/files /app/migrate \
      /home/impi/.pi \
 && chown -R "${IMPI_UID}:${IMPI_GID}" /app /home/impi
USER ${IMPI_UID}:${IMPI_GID}

CMD ["python", "-m", "impi.main"]

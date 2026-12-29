# syntax=docker/dockerfile:1
# impi engine image: Python 3.13 (engine) + Node 22 (the runtimes: pi, and the
# Claude Code and Codex ACP adapters) + the pi
# CLI; the engine installed from the workspace sources, the library it is
# built on (crucible-kit) from PyPI by the lock. Built locally by the installer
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

# The ACP adapters — the engine runs an agent whose runtime.kind is claude on
# Claude Code's (CLAUDE_ACP_BIN), one whose kind is codex on Codex's
# (CODEX_ACP_BIN) — from their own lockfile, the same way. Each brings its
# runtime as a native binary in a platform package, an OPTIONAL dependency
# (so no --omit=optional here: the adapter would start and find nothing to
# run); that binary is also what `impi runtime login` runs. Installed
# unconditionally: one image, and `impi agent add --runtime claude` (or
# `codex`) works out of the box. Telemetry is answered once more, for Claude
# Code's processes. Bump: edit a version in deploy/acp/package.json, then
# `make acp-lock`, then rebuild.
ENV DISABLE_TELEMETRY=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
COPY deploy/acp/package.json deploy/acp/package-lock.json /opt/acp/
RUN cd /opt/acp \
 && npm ci --ignore-scripts --omit=dev --no-audit --no-fund \
 && npm cache clean --force \
 && ln -s /opt/acp/node_modules/.bin/claude-agent-acp /usr/local/bin/claude-agent-acp \
 && ln -s /opt/acp/node_modules/.bin/codex-acp /usr/local/bin/codex-acp

# Antigravity's CLI, which an agent whose runtime.kind is antigravity runs on
# (ANTIGRAVITY_BIN) — only when asked for (WITH_ANTIGRAVITY=1): it is Google's
# own binary, under Google's terms, and adds some 355 MB. From Google's release
# as the ACP registry lists it, pinned by build and checksum. The program
# replaces its own file when it finds a newer one; here it cannot, the file
# being root's. Bump: the build and both sums from
# https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json
ARG WITH_ANTIGRAVITY=0
ARG ANTIGRAVITY_BUILD=1.5.32-6473668667244544
ARG ANTIGRAVITY_SHA256_AMD64=e27ebe5049e0dd31d5d7340ac02375e15cacc892e879050343ad2446ffb35a5b
ARG ANTIGRAVITY_SHA256_ARM64=81645d3773b58e47a172b714110cc86ac98ff3533d60bd6169b736234817fa32
RUN set -eu; \
    [ "$WITH_ANTIGRAVITY" = 1 ] || exit 0; \
    case "$(dpkg --print-architecture)" in \
      amd64) path=linux-x64/cli_linux_x64; sum="$ANTIGRAVITY_SHA256_AMD64" ;; \
      arm64) path=linux-arm/cli_linux_arm64; sum="$ANTIGRAVITY_SHA256_ARM64" ;; \
      *) echo "no Antigravity build pinned for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], "/tmp/agy.tgz")' \
      "https://storage.googleapis.com/antigravity-public/antigravity-cli/${ANTIGRAVITY_BUILD}/${path}.tar.gz"; \
    echo "${sum}  /tmp/agy.tgz" | sha256sum -c -; \
    tar -xzf /tmp/agy.tgz -C /tmp antigravity; \
    install -m 0755 /tmp/antigravity /usr/local/bin/agy; \
    rm -f /tmp/agy.tgz /tmp/antigravity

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
COPY packages/impi/pyproject.toml packages/impi/
# `--extra mongo` brings another inventory backend. A few hundred kilobytes,
# paid once here so that choosing MongoDB is a setting an operator flips rather
# than an image they rebuild; `--extra postgres` and `--extra mysql` (the
# relational store's drivers) likewise. `--extra connections` (cryptography, for the
# accounts people connect) and `--extra otel` (the trace exporter, for a
# collector named in TELEMETRY_OTLP_ENDPOINT) are there for the same reason.
# The secret tool ships here because agents run it — `secret-exec` has to be on
# their PATH, and `ward-admin` is how an operator drives the broker from this
# side. The BROKER is deliberately not installed: naming the packages is what
# keeps its Vault adapter and its certificate authority out of this image.
COPY packages/wardline/pyproject.toml packages/wardline/
COPY packages/ward/pyproject.toml packages/ward/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace \
        --package impi --extra mongo --extra postgres --extra mysql --extra connections --extra otel \
        --package wardline
# The pages of the library the engine is built on, for its own support agent
# ($IMPI_ROOT/docs/crucible): out of the source distribution of the version
# uv.lock names, checked against the hash the lock holds for it. Before the
# sources, so that a change to them does not fetch it again.
COPY deploy/library_pages.py /tmp/library_pages.py
RUN python3 /tmp/library_pages.py uv.lock crucible-kit docs/crucible \
    && rm /tmp/library_pages.py
COPY packages/impi/ packages/impi/
COPY packages/wardline/ packages/wardline/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package impi --extra mongo --extra postgres --extra mysql --extra connections --extra otel \
        --package wardline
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

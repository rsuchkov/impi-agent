.PHONY: install test test-serial extension-test test-mongo test-postgres test-mysql run run-bg stop reload lint relay-lint relay-test installer-lint installer-test e2e-install pi-lock acp-lock

install:
	uv sync

# The library's suite (packages/crucible, with its runtime extensions' tests),
# then the applications' — two runs, since each has a `tests` package of its
# own. In parallel, one worker per core (pytest-xdist): a test that binds a
# server asks the system for a port (port 0, then .port), so workers never
# collide — `make lint` refuses a fixed one. worksteal: a worker that runs dry
# takes tests queued on a busy one, since the slow tests sit together in a few
# files. -q because -v lines from many workers interleave into noise; a failure
# still prints in full.
CRUCIBLE_DIR = packages/crucible
test:
	$(MAKE) -C $(CRUCIBLE_DIR) test
	uv run pytest -n auto --dist worksteal -q

# The same suites in one process each, in file order, with every test named:
# for chasing a failure, or a test that passes alone and fails beside another.
test-serial:
	$(MAKE) -C $(CRUCIBLE_DIR) test-serial
	uv run pytest -v

# The library's own: its runtime extensions' tests, and the store conformance
# suite against a real Mongo, PostgreSQL or MySQL in a throwaway container.
extension-test test-mongo test-postgres test-mysql:
	$(MAKE) -C $(CRUCIBLE_DIR) $@

run:
	uv run python -m impi.main

# Background run with a persistent log (survives reboots, unlike /tmp). Appends:
# a restart is usually how you react to something odd, and truncating here would
# destroy the evidence for it.
run-bg:
	@mkdir -p data/logs
	@nohup uv run python -m impi.main >> data/logs/engine.log 2>&1 & \
		echo "engine started in background; logs: data/logs/engine.log"

# Graceful stop + stray cleanup. SIGTERM lets the engine close its pi children;
# the pi sweep is only a backstop for processes orphaned by a prior hard kill.
# The [i] bracket keeps the pattern from matching this recipe's own shell.
# pi masks its argv to "pi" (process.title), so match it by comm + node exe.
stop:
	@pkill -TERM -f '[i]mpi\.main' && echo "engine signalled to stop" || echo "no engine process found"
	@for p in $$(pgrep -x pi 2>/dev/null); do \
		case "$$(readlink /proc/$$p/exe 2>/dev/null)" in \
			*pi-node*) kill "$$p" 2>/dev/null && echo "killed orphan pi process $$p" ;; \
		esac ; \
	done ; true

# Hot-reload agent profiles: re-read every agent.yaml + .pi/* so each agent's
# next turn spawns pi with the new config (conversation memory survives). Sends
# SIGHUP; same [i] bracket trick as `stop` so the pattern skips this recipe.
# -n (newest match only) targets the python engine, not the `uv run` wrapper
# that also matches — signalling both makes uv forward and the engine reload twice.
reload:
	@pkill -HUP -n -f '[i]mpi\.main' && echo "reload signalled" || echo "no engine process found"

# The library by its own rules (its layers, its names, its tests), then the
# applications: their layers against the library's, and the same checks of
# modules and test ports, run over their sources by the library's scripts.
APP_SOURCES = $(filter-out $(CRUCIBLE_DIR)/src,$(wildcard packages/*/src))
lint:
	$(MAKE) -C $(CRUCIBLE_DIR) lint
	uv run ruff check packages tests scripts
	uv run lint-imports
	uv run python $(CRUCIBLE_DIR)/scripts/check_facades.py $(APP_SOURCES)
	uv run python $(CRUCIBLE_DIR)/scripts/check_test_ports.py --requires-port=WardServer,HostConfig tests
	uv run pyright

# The browser relay is Go, so it sits outside ruff/pyright/pytest. The image
# build runs `go vet` and `go test` too — that is what protects a release when
# no Go toolchain is installed here. These targets are for working on it.
RELAY_DIR = packages/browser-relay
relay-lint:
	@command -v go >/dev/null 2>&1 \
		|| { echo "no go toolchain — the image build runs these instead"; exit 0; }
	cd $(RELAY_DIR) && go vet ./... && gofmt -l . | (! grep .)
	@echo "relay-lint OK"

# -race needs cgo, which the static image build cannot use; here it can.
relay-test:
	@command -v go >/dev/null 2>&1 \
		|| { echo "no go toolchain — the image build runs these instead"; exit 0; }
	cd $(RELAY_DIR) && go test -race ./...

# Installer shell sources: shellcheck locally if present, else via a container.
INSTALLER_SH = install.sh installer/main.sh installer/bin/impi installer/lib/*.sh installer/tests/e2e.sh scripts/release.sh
installer-lint:
	@if command -v shellcheck >/dev/null 2>&1; then \
		shellcheck -x -s bash -e SC1091 $(INSTALLER_SH); \
	else \
		podman run --rm -v "$$PWD:/mnt:ro,z" -w /mnt docker.io/koalaman/shellcheck:stable \
			-x -s bash -e SC1091 $(INSTALLER_SH); \
	fi
	@for f in $(INSTALLER_SH); do bash -n $$f || exit 1; done
	@echo "installer-lint OK"

# Refresh deploy/<runtime>/package-lock.json after a version bump in its
# package.json: `make pi-lock` for pi and the browser tool (both images install
# from it), `make acp-lock` for the ACP adapters — Claude Code's and Codex's (the engine image).
# npm locally if present, else the same Node image the Dockerfiles build on; the
# lock is what the images install from (npm ci --ignore-scripts).
RUNTIME_LOCKS = pi acp
$(RUNTIME_LOCKS:%=%-lock):
	@dir=deploy/$(@:-lock=); if command -v npm >/dev/null 2>&1; then \
		cd $$dir && npm install --package-lock-only --ignore-scripts --no-audit --no-fund; \
	else \
		podman run --rm -v "$$PWD/$$dir:/w:z" -w /w docker.io/library/node:22-bookworm-slim \
			npm install --package-lock-only --ignore-scripts --no-audit --no-fund; \
	fi
	@uv run python scripts/check_runtime_locks.py --fill $(@:-lock=)

# bats unit tests for the installer libraries.
installer-test:
	@if command -v bats >/dev/null 2>&1; then \
		bats installer/tests; \
	else \
		podman run --rm -v "$$PWD:/code:ro,z" -w /code docker.io/bats/bats:latest installer/tests; \
	fi

# Full local install into a throwaway IMPI_HOME (Linux + podman/docker; slow).
# KEEP=1 leaves the stack running for inspection; E2E_LLM=1 adds a live DM check.
# STORE=mongo installs the inventory on MongoDB instead of a SQLite file.
e2e-install:
	bash installer/tests/e2e.sh

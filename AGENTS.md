# AGENTS.md

Instructions for AI coding agents (and humans) working in this repository.

**impi** is a personal multi-agent system for chat. Each agent is a bot account on
a chat platform (Mattermost or Slack); the engine hosts many in one process, or —
optionally — gives each a container of its own. The engine never calls an LLM
directly: every agent turn is delegated to the external
[`pi`](https://github.com/earendil-works/pi) coding agent, spawned as a subprocess
(`pi --mode rpc`) and driven over line-delimited JSON.

- Project overview and quickstart: [README.md](README.md).
- Architecture, configuration, and guides: [docs/](docs/).

## Commands

| Command | What it does |
|---|---|
| `make install` | `uv sync --all-extras` — the workspace with every extra, and the library at the version it is held to — then `make library-pages` |
| `make library-pages` | the pages of that version of the library into `docs/crucible` (ignored by git), from its source distribution, by the hash in `uv.lock` |
| `make dev-crucible` | put a checkout of the library beside this repository (`../crucible`) in the pinned release's place, editable — then run targets with `UV_NO_SYNC=1`; `make install` returns to the pin |
| `make run` | run the engine (`python -m impi.main`) |
| `make run-bg` | run in the background, logging to `data/logs/engine.log` |
| `make stop` | stop the engine and sweep orphaned `pi` children |
| `make reload` | hot-reload agent profiles (re-read every `agent.yaml` + `.pi/`) |
| `make test` | the applications' suite under `tests/`, in parallel, a worker per core |
| `make test-serial` | the same suite in one process with `-v`: for chasing a failure, or a test that fails only beside another |
| `make lint` | ruff + import-linter (the contracts that name an application) + the facade and test-port checks + pyright |
| `make relay-lint` | `go vet` + `gofmt` over the browser relay (skipped without Go) |
| `make relay-test` | `go test -race` over the browser relay (skipped without Go) |
| `make installer-lint` | shellcheck + `bash -n` over `install.sh` / `installer/` |
| `make installer-test` | bats unit tests for the installer libraries |
| `make e2e-install` | full throwaway compose install (Linux; slow, needs podman/docker) |
| `make e2e-install BROWSER=1` | the same, with the browser axis installed and driven end to end |
| `make e2e-install AGENTS=1` | the same, with each agent in a container of its own |
| `make e2e-install UPDATE_FROM=v0.24.0` | install that release, then `impi update` to the newest tag and assert the stack moved |

Three project review commands live in `.claude/commands/`: `/arch-review` (the
library's architecture rules and what this file adds to them, applied to a
change), `/docs-review` (docs, changelog,
`.env.example` and the `support` agent against the code) and `/global-review`
(both, plus a security review and the full e2e install, in one report — run it
before a release).

Run `make lint` and `make test` before considering a change done; both must be
green. Touching `install.sh`, `installer/`, or `deploy/` additionally requires a
green `make installer-lint` + `make installer-test`; touching
`packages/browser-relay` requires `make relay-lint` + `make relay-test`. The
browser image build runs the relay's vet and tests too, so a release is covered
on a machine with no Go toolchain — but not before the image is built.

## Project structure

A [uv](https://docs.astral.sh/uv/) workspace of four Python packages, plus one
Go program that lives beside them because it is application code like they
are. The library they are built on is not here:

- **`crucible`** — the reusable agent-runtime library (gateways, the runtime
  drivers, tools, interactivity, storage, and the neutral ports), in a
  repository of its own, [impi-lab/crucible](https://github.com/impi-lab/crucible),
  with its tests, docs, changelog and `AGENTS.md`. It is installed from PyPI
  as `crucible-kit` (imported as `crucible`), held to one exact version by
  `[tool.uv] constraint-dependencies` in the root `pyproject.toml`
  ([The library's version](#the-librarys-version)).
- **`packages/impi`** — the application: multi-agent wiring, the gateway factory,
  inter-agent tools, and the bundled `support` agent.
- **`packages/ward`** — the secret broker, a second application on the same
  library: it holds the credential to the secret store, asks a human, and hands
  values to a process. It runs in its own container beside the store, so the
  engine holds neither the credential nor the deciding. The two applications
  import nothing from each other, which import-linter enforces.
- **`packages/wardline`** — the secret tool: the `secret-exec` an agent runs, the
  `ward-admin` an operator runs, and the vocabulary they share with the broker.
  It ships in the engine's image (agents need it on their PATH) and imports
  nothing else in the workspace — the engine knows the protocol exists only in
  the sense that it installs the package.

- **`packages/runtime-relay`** — the front door of an agent's own container, for
  deployments that give each agent one: it starts the agent's runtime when the
  engine asks and relays it over a WebSocket. Same shape as the browser relay,
  which is where the name comes from. Imports nothing
  else in the workspace — the engine's dependency set staying out of the agent
  image is the point of the separate image — so it re-declares the handful of
  wire constants it shares with the driver, and a contract test compares the
  two copies.

- **`packages/browser-relay`** — the browser container's front door, in Go: it
  fronts Chrome's CDP port on a routable address, starts Chrome on the first
  client and stops it once the last one has been gone for the idle timeout, and
  answers its own health endpoint without waking it. Excluded from the uv
  workspace in the root `pyproject.toml`, since the `packages/*` glob would
  otherwise demand a `pyproject.toml` from it.

Alongside the packages (deliberately not intertwined with them):

- **`deploy/`** — the deployment Dockerfile + compose base/overlay files.
- **`installer/`** + **`install.sh`** — the curl|bash TUI installer, the host
  `impi` wrapper, and their bats tests. Bash 3.2 compatible (macOS).
- **`scripts/release.sh`** — cut a release (bump `VERSION`, tag `vX.Y.Z`, push).
- **`scripts/check_facades.py`**, **`scripts/check_test_ports.py`** — the
  library's own checks, copied so this repository's sources and tests are held
  to the same rules; when the library's change, the copies follow.

See the library's [architecture.md](https://github.com/impi-lab/crucible/blob/main/docs/architecture.md) and
[README.md](https://github.com/impi-lab/crucible/blob/main/README.md) for detail — don't
duplicate architecture here.

### The library's version

`crucible-kit` is pinned exactly: its major version is 0, so any release may
break. Taking a new one is a change of its own — the number in
`constraint-dependencies`, `uv lock`, whatever the applications must change
to meet it, `make library-pages` (the tests check that the pages the support
agent is sent to exist in it), the two copied checks in `scripts/` if the
library's changed, and
a changelog bullet for what an operator will see of it.

- **A feature that needs the library is two releases.** The library's first:
  change it in its repository, publish a pre-release there
  (`scripts/release.sh X.Y.ZrcN`), pin it here, and run this repository's gate
  and `make e2e-install` on it — the library has no end-to-end run of its
  own, so this is where its release is proved. Then the library's release,
  the pin moved to it, and the release here.
- **Both at once, before anything is published**: `make dev-crucible` puts the
  neighbouring checkout in the pin's place for tests and lint, whatever its
  version. The images do not see it — they install what the lock names — so
  the end-to-end run needs a published version.
- **The library's pages** are taken from the source distribution of the pinned
  version, by the hash in `uv.lock`, into `docs/crucible`
  (`deploy/library_pages.py`): the engine's image does it while it is built,
  `make install` and `make library-pages` do it in a checkout, where git
  ignores the directory. The support agent reads them there. What only this
  repository needs of the library is arranged here like this, not by changing
  what the library ships to everyone.
- **A release here is cut on a release of the library.** `scripts/release.sh`
  refuses while the pin is a pre-release, and refuses a lock in which
  anything from the index changed during the release itself.
- **The lock is what ships.** The three images install the library from the
  lock, hashes checked; the agents' image takes the tool bridge and the
  confinement launcher out of the same locked release
  (`deploy/locked_requirement.py`).

## Development principles

The principles are written down with the library, in
[its AGENTS.md](https://github.com/impi-lab/crucible/blob/main/AGENTS.md#development-principles),
and hold for every package in this repository — read them there: modularity
through ports, the runtime-neutral core, the library naming no application,
no module of nothing but imports, English only in code, `_svc` for service
instances, sorted imports at the top of the file, names that say what the
thing does and mean one thing, the names an application imports
(`tests/public_names.txt` there) kept as a promise. One of them is the
library's alone: the licence notice at the head of every source file — the
applications' files carry none, but for the two checks copied from it.

What this repository adds to them:

- **Composition happens in `impi/app.py`** (`main.py` is a thin entrypoint),
  and in `ward`'s own root for the broker: the library offers the pieces, an
  application wires them by constructor injection.
- **The applications are held to the library's boundary from their side.** The
  contracts in the root `pyproject.toml` are the ones that name an
  application — the two applications are strangers, the runtime relay and
  the secret tool stand alone, a runtime driver is named in one module of
  `impi`. The library's own layers are held by the contracts in its
  repository.
- **A library name an application starts to import should be on the
  library's list** (`tests/public_names.txt` in its repository), where its
  own test holds the name in place. Nothing here checks that: a name taken
  past the list works until the library renames it, and the pin is what
  keeps that from happening unannounced — add the name there in the same
  piece of work. The tests here do reach past the list, widely — about a
  hundred public names in four of every ten test files, and four private ones —
  for what only a test needs to see; nothing announces a rename of those, and
  what catches one is pyright (it reads `tests/`) and the suite, on the
  change that moves the pin.
- **Boundaries are enforced.** `make lint` runs ruff, import-linter, the
  facade and test-port checks (the library's scripts, copied into `scripts/`
  and run over the applications' sources and tests) and pyright. Keep it
  green.

## Testing

The rules are the library's — offline, a server on port 0, files under
`tmp_path`, waiting on a condition instead of wall time, a minute per test:
[the library's AGENTS.md](https://github.com/impi-lab/crucible/blob/main/AGENTS.md#testing).

The suite here is the applications' (`impi`, `ward`, `wardline`,
`runtime-relay`), under `tests/`; the library's own — with its runtime
extensions' tests and the store against MongoDB, PostgreSQL and MySQL — runs
in its repository, on every push to its `main` and every pull request. A test goes where the code it tests
lives: one that tests the library alone belongs there, not here. What both
suites need — a chat platform that records what it was told, connected
accounts in memory, an MCP server, `free_port()` and `serve_app()` — comes
from `crucible.testing`, which the library ships.

## Commits and changes

- **Commit only when explicitly asked.** Otherwise leave changes in the working tree
  and offer a commit — the maintainer reviews the uncommitted diff.
- **User-visible changes get a bullet in the changelog** under `Unreleased`
  (features, fixes, behavior changes — not internal refactors). `CHANGELOG.md`
  here is the applications' — and what `impi update` shows an operator. The
  library keeps its own, in its repository, in the words of someone building
  on it; when the version held here moves, what an operator will meet of the
  new one (a setting, a default, a refusal, a break) is told here, in the
  operator's words, with the version. The release script refuses to cut a
  release while `Unreleased` is empty.
- **Before a MINOR or MAJOR release, review the bundled `support` agent**
  (`packages/impi/src/impi/builtin_agents/agents/support/`) against what is
  shipping: its `agent.yaml` allowlist, `SYSTEM.md`, and every `skills/*/SKILL.md`.
  Ask three questions and act on the answers:
  1. Does a new capability need a tool in its allowlist, or a new/updated skill?
  2. Did anything it describes change — a path, a setting, a command, a default?
  3. Does a doc it points at still say what the skill claims it says?

  This agent ships inside the package, so nobody hits its staleness the way they
  hit a bug: it went five releases describing an engine that no longer existed
  and answering 403 on tools the docs promised. A patch release does not need
  this; a minor or major one is exactly when the gap opens.
- **Write commit messages inline** with `git commit -m` (not `-F <file>`).
- **State only what the change does** — concrete facts, not plans, discussion, or
  what was deferred. No verification either: test and lint counts describe the
  moment the commit was made, not the change, and they age badly in a log.
- **No `Co-Authored-By` trailer**, and no other generated attribution.

## Local development

Bring up a local Mattermost for development with compose:

```bash
podman compose up -d        # or: docker compose up -d
```

The web UI is at http://localhost:8065 (first visit: create the admin account).
Create a bot account, copy its token, and put it in `.env`. See
[README.md](README.md) for the full quickstart.

## Requirements and configuration

- **[uv](https://docs.astral.sh/uv/)** and **Python 3.13** (`.python-version`).
- The **`pi` CLI on `PATH`**: `npm i -g @earendil-works/pi-coding-agent` (needs Node.js),
  with **`rg` and `fd` 10+** beside it — `pi`'s `grep`/`find` use them and, offline,
  do not download them (Debian bookworm's `fd` 8.6 is too old).
- For an agent with the web-browsing skill, the **`playwright-cli` on `PATH`**:
  `npm i -g @playwright/cli`. The engine's image installs it; a `make run` on the
  host does not, so an agent that browses would fail there with nothing to point
  at. It also needs a browser to attach to — see [docs/browsing.md](docs/browsing.md).
- Configuration is pydantic-settings (the library's `crucible/config/`, a part per topic under
  one flat `Settings`; an application's own in its `config.py`); secrets live in
  `.env` (git-ignored), templated by `.env.example`. Full reference:
  [docs/configuration.md](docs/configuration.md). Settings are flat fields,
  validated as they load; families of keys are the exception, and the rule
  for them is the library's
  ([its AGENTS.md](https://github.com/impi-lab/crucible/blob/main/AGENTS.md#development-principles)).
  impi adds two families of its own: `CONNECTION_<FIELD>__<NAME>`, because the
  providers a deployment connects are named by the operator, open-ended, and
  each needs several fields — and `MODEL_PROXY_<FIELD>__<PROVIDER>` for the
  same reason: where each of those providers' accounts spend at a model is
  the operator's to name, per provider, URL and auth each. A new family needs
  a reason that strong.

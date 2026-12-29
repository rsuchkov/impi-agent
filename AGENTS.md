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
| `make install` | `uv sync` — install the workspace |
| `make run` | run the engine (`python -m impi.main`) |
| `make run-bg` | run in the background, logging to `data/logs/engine.log` |
| `make stop` | stop the engine and sweep orphaned `pi` children |
| `make reload` | hot-reload agent profiles (re-read every `agent.yaml` + `.pi/`) |
| `make test` | the library's suite (`packages/crucible`: the runtime extensions' `node --test`, needs Node 22.6+, then its pytest), then the applications' under `tests/` — each in parallel, a worker per core |
| `make test-serial` | the same suites in one process each with `-v`: for chasing a failure, or a test that fails only beside another |
| `make test-mongo`, `make test-postgres`, `make test-mysql` | the library's store suite against a real server in a throwaway container |
| `make lint` | the library's lint, then ruff + import-linter (the contracts that name an application) + the facade and test-port checks + pyright for the rest |
| `make relay-lint` | `go vet` + `gofmt` over the browser relay (skipped without Go) |
| `make relay-test` | `go test -race` over the browser relay (skipped without Go) |
| `make installer-lint` | shellcheck + `bash -n` over `install.sh` / `installer/` |
| `make installer-test` | bats unit tests for the installer libraries |
| `make e2e-install` | full throwaway compose install (Linux; slow, needs podman/docker) |
| `make e2e-install BROWSER=1` | the same, with the browser axis installed and driven end to end |
| `make e2e-install AGENTS=1` | the same, with each agent in a container of its own |
| `make e2e-install UPDATE_FROM=v0.24.0` | install that release, then `impi update` to the newest tag and assert the stack moved |

Three project review commands live in `.claude/commands/`: `/arch-review` (the
architecture rules of `packages/crucible/AGENTS.md` and what this file adds
to them, applied to a change), `/docs-review` (docs, changelog,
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

A [uv](https://docs.astral.sh/uv/) workspace of five Python packages, plus one
Go program that lives beside them because it is application code like they are:

- **`packages/crucible`** — the reusable agent-runtime library (gateways, the
  runtime drivers, tools, interactivity, storage, and the neutral ports).
  Application-agnostic, and self-contained: its own `Makefile`, tests, checks,
  docs, changelog, `AGENTS.md` and licence (MPL-2.0) live in its directory, and
  it is distributed as `crucible-kit` (imported as `crucible`).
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

See [packages/crucible/docs/architecture.md](packages/crucible/docs/architecture.md) and
[packages/crucible/README.md](packages/crucible/README.md) for detail — don't
duplicate architecture here.

## Development principles

The principles are written down with the library, in
[packages/crucible/AGENTS.md](packages/crucible/AGENTS.md#development-principles),
and hold for every package in this repository — read them there: modularity
through ports, the runtime-neutral core, the library naming no application,
no module of nothing but imports, English only in code, `_svc` for service
instances, sorted imports at the top of the file, names that say what the
thing does and mean one thing, the names an application imports
(`packages/crucible/tests/public_names.txt`) kept as a promise. One of them
is the library's alone: the licence notice at the head of every source file —
the applications' files carry none.

What this repository adds to them:

- **Composition happens in `impi/app.py`** (`main.py` is a thin entrypoint),
  and in `ward`'s own root for the broker: the library offers the pieces, an
  application wires them by constructor injection.
- **The applications are held to the library's boundary from their side.** The
  contracts in the root `pyproject.toml` are the ones that name an
  application — the library imports none of them, the two applications are
  strangers, the runtime relay and the secret tool stand alone, a runtime
  driver is named in one module of `impi`. The library's own layers are held
  by the contracts in `packages/crucible/pyproject.toml`.
- **A library name an application starts to import joins the list.**
  `tests/test_library_names.py` fails until
  `packages/crucible/tests/public_names.txt` has it.
- **Boundaries are enforced.** `make lint` runs the library's own lint
  (`make -C packages/crucible lint`), then ruff, import-linter, the facade and
  test-port checks (the library's scripts, run over the applications' sources
  and tests) and pyright for the rest. Keep it green.

## Testing

The rules are the library's — offline, a server on port 0, files under
`tmp_path`, waiting on a condition instead of wall time, a minute per test:
[packages/crucible/AGENTS.md](packages/crucible/AGENTS.md#testing).

There are two suites, and `make test` runs both: the library's under
`packages/crucible/tests/`, the applications' (`impi`, `ward`, `wardline`,
`runtime-relay`) under `tests/`. Each has a `tests` package of its own, so
they are two pytest runs, never one. A test goes where the code it tests
lives; a test of the library imports no application. What both need — a chat
platform that records what it was told, connected accounts in memory, an MCP
server, `free_port()` and `serve_app()` — comes from `crucible.testing`, never
from the other suite's modules.

## Commits and changes

- **Commit only when explicitly asked.** Otherwise leave changes in the working tree
  and offer a commit — the maintainer reviews the uncommitted diff.
- **User-visible changes get a bullet in a changelog** under `Unreleased`
  (features, fixes, behavior changes — not internal refactors). There are two:
  `packages/crucible/CHANGELOG.md` for what changed in the library, in the
  words of someone building on it, and `CHANGELOG.md` here for the
  applications — which is also what `impi update` shows an operator, so a
  library change an operator will meet (a setting, a default, a refusal, a
  break) is told here too, in the operator's words. The release script stamps
  both and refuses to cut a release while both are empty.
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
- Configuration is pydantic-settings (`crucible/config/`, a part per topic under
  one flat `Settings`; an application's own in its `config.py`); secrets live in
  `.env` (git-ignored), templated by `.env.example`. Full reference:
  [docs/configuration.md](docs/configuration.md). Settings are flat fields,
  validated as they load; families of keys are the exception, and the rule
  for them is the library's
  ([packages/crucible/AGENTS.md](packages/crucible/AGENTS.md#development-principles)).
  impi adds two families of its own: `CONNECTION_<FIELD>__<NAME>`, because the
  providers a deployment connects are named by the operator, open-ended, and
  each needs several fields — and `MODEL_PROXY_<FIELD>__<PROVIDER>` for the
  same reason: where each of those providers' accounts spend at a model is
  the operator's to name, per provider, URL and auth each. A new family needs
  a reason that strong.

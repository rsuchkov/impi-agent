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
| `make test` | the runtime extensions' `node --test` (needs Node 22.6+), then `uv run pytest -n auto --dist worksteal -q` — in parallel, a worker per core |
| `make test-serial` | the same suite in one process with `-v`: for chasing a failure, or a test that fails only beside another |
| `make lint` | ruff + import-linter (layer boundaries) + the text checks in `scripts/` + pyright |
| `make relay-lint` | `go vet` + `gofmt` over the browser relay (skipped without Go) |
| `make relay-test` | `go test -race` over the browser relay (skipped without Go) |
| `make installer-lint` | shellcheck + `bash -n` over `install.sh` / `installer/` |
| `make installer-test` | bats unit tests for the installer libraries |
| `make e2e-install` | full throwaway compose install (Linux; slow, needs podman/docker) |
| `make e2e-install BROWSER=1` | the same, with the browser axis installed and driven end to end |
| `make e2e-install AGENTS=1` | the same, with each agent in a container of its own |
| `make e2e-install UPDATE_FROM=v0.24.0` | install that release, then `impi update` to the newest tag and assert the stack moved |

Three project review commands live in `.claude/commands/`: `/arch-review` (the
architecture rules below, applied to a change), `/docs-review` (docs, changelog,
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

- **`packages/crucible`** — the reusable agent-runtime library (gateways, the `pi`
  driver, tools, interactivity, storage, and the neutral ports). Application-agnostic.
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

See [docs/architecture.md](docs/architecture.md) and
[packages/crucible/README.md](packages/crucible/README.md) for detail — don't
duplicate architecture here.

## Development principles

- **Modularity first.** One change = one module. Dependencies point inward through
  ports (Protocols); a backend's specifics live in a single adapter; composition
  happens in `impi/app.py` (`main.py` is a thin entrypoint); wiring is by
  constructor injection. Layer boundaries are enforced by import-linter (`make
  lint`), so a boundary breach fails the lint rather than surfacing at review.

- **Runtime-neutral core.** Everything in `crucible` is neutral unless it is
  a runtime's driver or the settings boundary: `runtimes/pi/`, `runtimes/acp/`
  (Claude Code and Codex through their ACP adapters, Antigravity, and any program speaking
  the protocol), and the knobs in `config/runtime.py` that name the runtimes (`pi_bin`,
  `claude_acp_bin`, `codex_acp_bin`, `antigravity_bin`, the `RUNTIME_*` words). What the drivers
  share — the session pool, a turn's limits, where a conversation's memory
  lives, a process's environment and scope — is `runtimes/common/`, neutral
  like the rest; the modules that delete or move memory (`sessions_cli.py`,
  `session_retention.py`, `runtime_storage.py`) go through it and name no
  runtime. A neutral module names no concrete runtime, and not only in imports:
  comments, docstrings, identifiers and strings use neutral terms ("the
  runtime", "the runtime's tool extension / session / UI request"), never
  "pi's …", never "ACP", "Claude", "Codex" or "Antigravity", and never a driver's prefix
  (`Pi…`, `Acp…`, `Claude…`). A new module is neutral
  wherever it sits — the package root included; code that needs both the
  driver and a neutral layer is split, the driver's half behind a port in
  `runtimes/pi/` (`ProfileNarrowing` / `narrow_pi_profile`) and the neutral
  half over the port. `scripts/check_names.py` enforces the words; the list of
  runtime-aware modules lives there. The other direction is a rule too: code
  inside a driver that reads nothing of the driver's — a function that would
  run unchanged under another runtime — belongs in `runtimes/common/`.
  `scripts/check_runtimes.py` flags a whole module of that kind (it imports no
  sibling and never names its runtime) and keeps drivers from importing each
  other; a function of that kind inside a mixed module is for review: ask it of
  every function a change adds to a driver.

- **The library names no application.** `crucible` is reusable, so nothing under
  it says "impi" — not in a message it emits, a file it writes, or a path it
  creates. The same goes for the other packages built on it: the check reads the
  workspace, so every package that is not the library counts as a name the
  library may not use. An application's name belongs in that application, and in
  the operator CLI that prints the advice.

  Both rules are checked by `scripts/check_names.py` (part of `make lint`) —
  they live in text rather than in imports, so import-linter cannot see them. A
  violation that is genuinely too costly to fix goes in that script's `ALLOWED`
  with its reason, and the check fails again if the line stops offending.

- **No module of nothing but imports.** A module whose body is only `import`
  statements (a docstring and an `__all__` aside) is a second name for things
  defined elsewhere: readers go there and find a signpost, two import paths
  drift apart, and it outlives its reason. Import from where a thing lives.
  The one facade a package gets is its `__init__.py`. Checked by
  `scripts/check_facades.py` (part of `make lint`), with the same `ALLOWED`
  escape hatch for a facade kept on purpose for a while.

- **English only in code** — strings, logs, comments, docstrings. Exceptions:
  intentional non-ASCII test data (mark it `# Non-ASCII on purpose`); an agent's own
  personality in its `SYSTEM.md` may be any language.

- **Name service instances with an `_svc` suffix** — a field, parameter, or local
  bound to a service reads as a service, not as data or a port (`widget_svc`,
  `interaction_svc`, not `widgets`). Ports and data keep plain names.

- **Sort imports.** ruff's isort (rule `I`) enforces grouped, sorted imports;
  `make lint` fails on drift. Run `uv run ruff check --fix` to sort.

- **Import at the top of the file, never inside a function** (rule `PLC0415`).
  A module's dependencies belong in one readable place: an import buried in a
  branch hides a layer crossing from review and from import-linter, which reads
  the module graph, and it turns an `ImportError` into a surprise on a path
  nobody exercised. If a top-level import would be circular, that is the design
  telling you the dependency points the wrong way — move the shared piece rather
  than hide the edge. Tests are exempt: there the import is often part of what
  the test asserts.

- **A name says what the thing does, and one name means one thing.** Name a
  module after what it is about (`auth_file`, not `credentials`), a function
  after what it returns or does (`executable_entries`, `check_inherited_env`
  that raises — not `env_pattern_problem` returning a reason or `""`), a
  predicate so its `True` reads (`idle_before`). Before adding a name, grep
  for it: the same word must not mean values in one place and names in another
  (`env` vs `inherit`), nor two different lookups in two modules (`_agent_for`).
  Avoid catch-alls (`_guard`, `_open`, `problems`, `_BASE_*`) unless the module
  leaves no doubt. When a series adds many names, list them
  (`git diff -U0 <base> | grep -E '^\+\s*(def|class) '`) and read the list once
  before calling it done.

- **Boundaries are enforced.** `make lint` runs ruff (incl. import sorting),
  import-linter (the layer contracts), `check_names`, `check_runtimes` and
  `check_facades` (the layout and text rules above), `check_test_ports` (the
  ports rule under Testing), and pyright (basic). Keep it green.

## Testing

Tests are offline (no network) and live under `tests/`. Add tests with changes,
keep the suite green (`make test`), and keep `make lint` green before finishing.

The suite runs in parallel, so a test may share nothing with another but what
it was handed:

- **A server in a test binds port 0 and the test reads `.port` after
  `start()`** (every server the engine starts has the property). Build URLs
  from it. Where an address must be known before the server starts — a URL
  its own constructor takes — `free_port()` in `tests/conftest.py` gives one,
  with a narrow race; `serve_app()` there serves a test's own aiohttp app on
  a port of the system's choosing. `scripts/check_test_ports.py` (part of
  `make lint`) refuses a fixed port.
- **Files go under `tmp_path`, environment through `monkeypatch`** — never a
  fixed path, the working directory, or `os.environ` by hand.
- **Wait on an event or a clock, not on wall time.** A test that sleeps to let
  something happen is slow when it passes and flaky when the machine is busy:
  wait for the condition itself (`wait_until()` in `tests/conftest.py`, an
  `asyncio.Event`), drive time with a fake clock, or give the code under
  test a short threshold by parameter. A public module constant that exists
  to be tuned (`REDRAW_INTERVAL_S`, `POLL_INTERVAL`) may be patched through
  `monkeypatch`; a private name (`_POLL_S`, `_now`) may not — make it a
  parameter of the code instead.
- **Every test has a minute** (`timeout = 60` in `pyproject.toml`): a hang
  fails with its stack instead of holding the run. A test that honestly needs
  longer says so with `@pytest.mark.timeout(...)`.

## Commits and changes

- **Commit only when explicitly asked.** Otherwise leave changes in the working tree
  and offer a commit — the maintainer reviews the uncommitted diff.
- **User-visible changes get a bullet in `CHANGELOG.md`** under `Unreleased`
  (features, fixes, behavior changes — not internal refactors). The release
  script refuses to cut a release while that section is empty.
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
  validated as they load. Families of keys are the exception, read by a method:
  the per-agent `AGENTS_<KIND>__<AGENT>`, and `RUNTIME_ENV__<AXIS>` — each
  compose overlay names the variables it adds for the agents under a key of its
  own, because overlays cannot merge one list — and impi's
  `CONNECTION_<FIELD>__<NAME>`, because the providers a deployment connects
  are named by the operator, open-ended, and each needs several fields — and
  `MODEL_PROXY_<FIELD>__<PROVIDER>` for the same reason: where each of those
  providers' accounts spend at a model is the operator's to name, per
  provider, URL and auth each. A new family needs a reason that strong.

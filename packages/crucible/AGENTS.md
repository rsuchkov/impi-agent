# AGENTS.md

Instructions for AI coding agents (and humans) working on **crucible**.

crucible is a library for building agent applications on coding-agent
runtimes: gateways to chat platforms and to an application's own clients, a
driver per runtime, typed tools, interactivity, storage, scheduling — every
piece behind a neutral port, so an application composes the ones it wants and
replaces any of them. It knows nothing about any application built on it.

- What is inside and how the pieces fit: [README.md](README.md),
  [docs/architecture.md](docs/architecture.md).
- Building an application on it: [docs/building-an-app.md](docs/building-an-app.md).

## Commands

| Command | What it does |
|---|---|
| `make install` | `uv sync --all-extras --inexact` — the package with every extra, and the tools the checks need |
| `make test` | the runtime extensions' `node --test` (needs Node 22.6+), then `uv run pytest -n auto --dist worksteal -q` — in parallel, a worker per core |
| `make test-serial` | the same suite in one process with `-v`: for chasing a failure, or a test that fails only beside another |
| `make test-mongo`, `make test-postgres`, `make test-mysql` | the store conformance suite against a real server in a throwaway container (podman or docker) |
| `make lint` | ruff + import-linter (layer boundaries) + the text checks in `scripts/` + pyright |

Run `make lint` and `make test` before considering a change done; both must be
green. A change to the store runs the three server suites too.

## Layout

- **`src/crucible/`** — the package. Distributed as `crucible-kit`, imported as
  `crucible`.
- **`tests/`** — its tests, `tests/fakes/` for what only they use.
- **`scripts/`** — the checks `make lint` runs beside ruff, import-linter and
  pyright.
- **`docs/`** — the pages about the library itself.
- **`CHANGELOG.md`**, **`LICENSE`** (MPL-2.0).

See [docs/architecture.md](docs/architecture.md) for the layers — don't
duplicate architecture here.

## Development principles

- **Modularity first.** One change = one module. Dependencies point inward through
  ports (Protocols); a backend's specifics live in a single adapter; composition
  happens in the application, in one module of its own (the library offers the
  pieces and the helpers that wire them, never a running whole); wiring is by
  constructor injection. Layer boundaries are enforced by import-linter (`make
  lint`, the contracts in `pyproject.toml`), so a boundary breach fails the lint
  rather than surfacing at review.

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
  `src/` says the name of an application built on it — not in a message it
  emits, a file it writes, or a path it creates. The applications the check
  knows are listed in `scripts/check_names.py` (`APPLICATIONS`): the ones
  developed beside the library, whose words are the likeliest to leak in. An
  application's name belongs in that application, and in the operator CLI that
  prints the advice.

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

- **Settings are flat fields, validated as they load.** One `Settings`
  (`crucible/config/`), put together from a part per topic; a knob is a flat
  name, never a nested `X__Y`, with a default that keeps an existing
  deployment working. Families of keys are the exception, read by a method:
  the per-agent `AGENTS_<KIND>__<AGENT>`, and `RUNTIME_ENV__<AXIS>` — each
  compose overlay of a deployment names the variables it adds for the agents
  under a key of its own, because overlays cannot merge one list. An
  application may have families of its own in its own settings. A new family
  needs a reason that strong, written down here.

- **A name an application imports is a promise.** `tests/public_names.txt`
  lists what the applications built on the library take from it —
  `module:name`, one per line — and what the docs show in their examples;
  `tests/test_public_names.py` imports every one. A name that moves or is
  renamed fails there: that is a break, discussed before it is made and told in
  the changelog, and only then is the line changed. A new name an application
  is meant to use joins the list.

- **Every source file carries the licence notice.** The library is under the
  Mozilla Public License 2.0 (`LICENSE`), whose terms follow the file, so each
  Python, TypeScript and JavaScript file under `src/`, `tests/` and `scripts/`
  starts with the licence's three-line notice. `scripts/check_license_notice.py`
  (part of `make lint`) names a file without it, and `--fix` writes it.

- **Boundaries are enforced.** `make lint` runs ruff (incl. import sorting),
  import-linter (the layer contracts), `check_names`, `check_runtimes` and
  `check_facades` (the layout and text rules above), `check_test_ports` (the
  ports rule under Testing), `check_license_notice`, and pyright (basic). Keep
  it green.

## Testing

Tests are offline (no network) and live under `tests/`. Add tests with changes,
keep the suite green (`make test`), and keep `make lint` green before finishing.

What a test of an application needs as much as a test here — a chat platform
that records what it was told, connected accounts kept in memory, an MCP
server, a provider that issues tokens, a server on a port the system picks —
is in `crucible.testing`, shipped with the package; what stands in for a
runtime is in its driver's `testing` module (`runtimes/pi/testing.py`,
`runtimes/acp/testing.py`). They are source like the rest: neutral, under
the same lint, their public names on the list of names an application
imports, and imported by nothing the engine runs (a contract). A fake only the library's own tests use stays in
`tests/fakes/`.

The suite runs in parallel, so a test may share nothing with another but what
it was handed:

- **A server in a test binds port 0 and the test reads `.port` after
  `start()`** (every server the engine starts has the property). Build URLs
  from it. Where an address must be known before the server starts — a URL
  its own constructor takes — `free_port()` in `crucible.testing.servers`
  gives one, with a narrow race; `serve_app()` there serves a test's own
  aiohttp app on a port of the system's choosing.
  `scripts/check_test_ports.py` (part of `make lint`) refuses a fixed port.
- **Files go under `tmp_path`, environment through `monkeypatch`** — never a
  fixed path, the working directory, or `os.environ` by hand.
- **Wait on an event or a clock, not on wall time.** A test that sleeps to let
  something happen is slow when it passes and flaky when the machine is busy:
  wait for the condition itself (`wait_until()` of `crucible.testing.waiting`, an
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
- **A change an application or its operator can see gets a bullet in
  `CHANGELOG.md`** under `Unreleased` (features, fixes, behavior changes — not
  internal refactors).
- **Backward compatibility is not owed before 1.0.** While the major version is
  0, a change may break compatibility (a renamed setting, a changed key, a
  dropped shim) rather than carry a legacy alias for it. Two conditions: each
  specific break is discussed with the maintainer **before** it is made, and
  the changelog says what breaks, marked **Breaks:**.
- **Write commit messages inline** with `git commit -m` (not `-F <file>`).
- **State only what the change does** — concrete facts, not plans, discussion, or
  what was deferred. No verification either: test and lint counts describe the
  moment the commit was made, not the change, and they age badly in a log.
- **No `Co-Authored-By` trailer**, and no other generated attribution.

## Requirements

- **[uv](https://docs.astral.sh/uv/)** and **Python 3.13**.
- **Node.js 22.6+** for the runtime extensions' tests.
- A container runtime (podman or docker) for the store suites on a real
  server. Nothing else here needs a runtime's program, a chat platform or the
  network: every test runs against a stand-in.

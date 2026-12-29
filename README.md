<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.png">
  <img src="docs/assets/logo-light.png" alt="impi" width="420">
</picture>

**A personal multi-agent system for chat.**

[![release](https://img.shields.io/github/v/tag/rsuchkov/impi-agent?label=release&sort=semver&color=2e2d36)](https://github.com/rsuchkov/impi-agent/releases)
[![python](https://img.shields.io/badge/python-3.13-2e2d36)](.python-version)
[![runs on](https://img.shields.io/badge/agent-pi-2e2d36)](https://github.com/earendil-works/pi)

[Install](#install) · [Docs](docs/README.md) · [Architecture](https://github.com/impi-lab/crucible/blob/main/docs/architecture.md) · [Changelog](CHANGELOG.md)

</div>

---

Each agent is a bot account on a chat platform (Mattermost or Slack) with its
own personality and tools. One deployment runs many of them and routes
conversations between people and agents — and between agents.

> [!NOTE]
> **The `crucible` library has moved to a repository of its own:
> [impi-lab/crucible](https://github.com/impi-lab/crucible).** It was `packages/crucible` here up to
> v0.79.0; its history and release tags went with it. This repository installs
> it from PyPI as [`crucible-kit`](https://pypi.org/project/crucible-kit/).
> Issues and pull requests about the library — the gateways, the runtime
> drivers, the tools, the store — belong there; about `impi`, `ward`, the
> installer and the deployment, here.

## What it does

- **Many agents, one deployment.** Each with its own personality, its own tool
  allowlist, and its own model if it needs one. → [creating-agents.md](docs/creating-agents.md)
- **Acting as the person.** Someone connects their own GitLab (or any OAuth
  2.0) account — or a system with no OAuth, by entering a credential of their
  own — once, in a direct message, and the agent's tools act with their
  rights — the token never reaches the model. → [connections.md](docs/connections.md)
- **Answers you can click.** Buttons, forms and approval cards in the chat
  itself, so a turn can ask before it acts. → [creating-agents.md](docs/creating-agents.md)
- **Skills you hand out.** A shared library installed from a directory or a
  repository, given to the agents that need it. → [skills.md](docs/skills.md)
- **Work on a schedule.** One-off and recurring runs, and an honest account of
  a run that did not happen. → [tasks.md](docs/tasks.md)
- **Secrets an agent can use but never read.** A broker in its own container
  holds the credential, asks a human, and hands the value to a process — never
  into the model's context. → [secrets.md](docs/secrets.md)
- **An honest account of the boundaries.** What the engine protects, what it
  does not, and what a deployment adds. → [security.md](docs/security.md)
- **A real browser.** Headless Chrome in a container of its own, driven over
  `playwright-cli`, on a network that cannot reach the chat server.
  → [browsing.md](docs/browsing.md)
- **A container per agent.** Optional: its own image, its own volumes, its own
  broker certificate. → [agent-containers.md](docs/agent-containers.md)
- **State that need not live with the engine.** Conversations, schedules and
  approvals in a SQLite file by default, or on PostgreSQL, MySQL or MongoDB when the
  engine should be replaceable. → [storage.md](docs/storage.md)
- **Files in both directions.** Attachments people send, files and screenshots
  agents send back. → [files.md](docs/files.md)
- **Your own services.** Plug a program in over WebSocket as if it were another
  chat platform, or over a request/turn HTTP API when it cannot hold a socket.
  → [ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md), [http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md)

## How it works

The engine does **not** call an LLM directly. Every agent turn is delegated to
a runtime the agent's profile names: the external
[`pi`](https://github.com/earendil-works/pi) coding agent, driven over
line-delimited JSON, or Claude Code, OpenAI's Codex or Google's Antigravity,
over [ACP](https://agentclientprotocol.com). The runtime owns the model
connection, the built-in tools and the agent's on-disk memory; the engine owns
identity, routing, persistence, interactivity, and the domain tools — and runs
agents of every kind side by side.

```mermaid
flowchart TB
  U(("person"))
  U -->|message| GW
  GW -->|reply| U

  subgraph engine["engine"]
    GW["gateway<br/>Mattermost · Slack · ws · http"] --> FLOW["AgentFlow"]
    FLOW --> RT["PiRuntime"]
    TS["tool-server"] --> FLOW
  end

  RT -->|"spawn, then JSONL"| PI["pi --mode rpc<br/>model · built-in tools · memory"]
  PI -->|"typed tools"| TS
```

By default `pi` runs as a child process of the engine. With
[agent containers](docs/agent-containers.md) it runs in the agent's own
container instead, behind `runtime-relay`, and the engine reaches it over a
network only the two of them share.

## Status

Early development (see [`VERSION`](VERSION); pre-1.0 under SemVer, so interfaces
and layout may still change). Usable for its purpose, but not yet
production-hardened.

## Install

The one-liner deploys impi (and optionally a Mattermost Team Edition) with
compose, walks you through an interactive setup, and creates your first agents:

```bash
curl -fsSL https://raw.githubusercontent.com/rsuchkov/impi-agent/main/install.sh | bash
```

Needs Linux or macOS, git, and Docker (compose v2) or podman. Afterwards manage
the deployment with the `impi` wrapper (`impi status|logs|restart|reload|agent
add|agent sync|escape|update|doctor|uninstall`). Full guide: [docs/installation.md](docs/installation.md).

The rest of this README is the **development** setup — running the engine from
a checkout.

## Repository layout

This is a [uv](https://docs.astral.sh/uv/) workspace of four Python packages
and, beside them, one Go program — built on a library that lives elsewhere:

- **[`crucible`](https://github.com/impi-lab/crucible)** — a reusable agent-runtime library: platform gateways,
  the runtime drivers (`pi`, and Claude Code, Codex and Antigravity over ACP), typed tools,
  interactivity, session storage, and the
  neutral ports everything is built against. Knows nothing about any specific
  application. It is not in this repository: it has its own
  ([impi-lab/crucible](https://github.com/impi-lab/crucible), Mozilla Public License 2.0), is installed
  from PyPI as `crucible-kit`, and is held here to one exact version (the
  root `pyproject.toml`). See [its README](https://github.com/impi-lab/crucible/blob/main/README.md).
- **`packages/impi`** — the application: multi-agent wiring, the Mattermost/Slack
  gateway factory, inter-agent choreography tools, and the bundled `support`
  agent. It composes crucible into a running engine.
- **`packages/ward`** — the optional secret broker: a second, much smaller
  application on the same library, deployed in its own container beside the
  store it opens. See [docs/secrets.md](docs/secrets.md).
- **`packages/wardline`** — the tool that talks to it: `secret-exec` for an
  agent, `ward-admin` for an operator, and the vocabulary they share.
- **`packages/browser-relay`** — the optional browser container's front door, in
  Go: it fronts Chrome's debugging port, starts Chrome on the first client and
  stops it when the last one leaves, so an idle deployment does not pay for it.
- **`packages/runtime-relay`** — the same shape, for an agent's own container:
  it starts that agent's runtime when the engine asks and relays it. Ships in
  the agent image and imports nothing else in the workspace.
  See [docs/agent-containers.md](docs/agent-containers.md).

## Prerequisites

- **[uv](https://docs.astral.sh/uv/)** and **Python 3.13** (`.python-version`).
- **The `pi` CLI on `PATH`** — `npm i -g @earendil-works/pi-coding-agent`
  (requires Node.js). Authenticate it once (`pi` supports a subscription login or
  an OpenAI-compatible endpoint — see [docs/runtime-notes.md](docs/runtime-notes.md)).
- **Optional: the Claude Code ACP adapter on `PATH`** — `npm i -g
  @agentclientprotocol/claude-agent-acp`, for an agent with `runtime.kind:
  claude`; each such agent signs in on its own (`impi runtime login <agent>`)
  or runs on `LLM_API_KEY`. The engine image ships it.
- **Optional: the Codex ACP adapter on `PATH`** — `npm i -g
  @agentclientprotocol/codex-acp` (it brings the Codex CLI), for an agent
  with `runtime.kind: codex`; each such agent signs in on its own with a
  ChatGPT account (`impi runtime login <agent>`) or runs on `LLM_API_KEY`. The
  engine image ships it.
- **Optional: Google's Antigravity CLI (`agy`) on `PATH`**, for an agent with
  `runtime.kind: antigravity`; the engine image has it only when built with
  `WITH_ANTIGRAVITY=1`.
- **`rg` and `fd` 10 or later on `PATH`** — `pi`'s `grep` and `find` tools use
  them and, offline, will not download them (Debian bookworm's `fd` 8.6 is too
  old). The images ship both.
- **podman or docker** — only for the local Mattermost stack in development.

## Quickstart

```bash
# 1. Install dependencies
make install

# 2. Start a local Mattermost (http://localhost:8065 — create the admin + a team)
podman compose up -d          # or: docker compose up -d

# 3. In Mattermost, create a bot account and copy its access token
#    (System Console → Integrations → Bot Accounts).

# 4. Configure the engine
cp .env.example .env
#    - set AGENTS_PATH to a directory that holds your agents
#    - add the bot token. The simplest first agent is the bundled `support`
#      agent: set AGENTS_MM_TOKEN__SUPPORT=<token> and it appears automatically.

# 5. Run
make run
```

To add your own agent (its profile, tools, and personality), see
[docs/creating-agents.md](docs/creating-agents.md).

## Common commands

| Command | What it does |
|---|---|
| `make install` | `uv sync --all-extras` — install the workspace, and the library at the version it is held to — then `make library-pages` |
| `make library-pages` | fetch the pages of that version of the library into `docs/crucible` (ignored by git), where the support agent reads them |
| `make dev-crucible` | work on the library too: a checkout of it at `../crucible` takes the pinned release's place (then `UV_NO_SYNC=1 make test`) |
| `make run` | run the engine in the foreground |
| `make run-bg` | run in the background, logging to `data/logs/engine.log` |
| `make stop` | signal the engine to stop and sweep orphaned `pi` children |
| `make reload` | hot-reload agent profiles (re-read every `agent.yaml`; idle processes pick up `SYSTEM.md` and skills) |
| `make test` | the suite (`tests/`), in parallel (a worker per core); the library's own runs in its repository |
| `make test-serial` | the same suite in one process, every test named: for chasing a failure |
| `make lint` | ruff + import-linter (the contracts that name an application) + the facade and test-port checks + pyright |
| `make installer-lint` | shellcheck + syntax check for the installer scripts |
| `make installer-test` | bats unit tests for the installer libraries |
| `make relay-lint` / `make relay-test` | `go vet` + tests for the browser relay (skipped without Go) |
| `make e2e-install` | full throwaway install via compose (Linux; slow) |
| `make e2e-install BROWSER=1` | the same, with the browser axis driven end to end |
| `make e2e-install AGENTS=1` | the same, with each agent in a container of its own |
| `make e2e-install UPDATE_FROM=v0.24.0` | install that release, then `impi update` to the newest tag and assert the stack moved |

## Documentation

- [docs/installation.md](docs/installation.md) — the installer, the `impi` wrapper, updates.
- [crucible: architecture.md](https://github.com/impi-lab/crucible/blob/main/docs/architecture.md) — how the engine works, the layers, and the request flows.
- [crucible: building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md) — a bot of your own on the `crucible` library.
- [docs/creating-agents.md](docs/creating-agents.md) — write and register an agent.
- [docs/skills.md](docs/skills.md) — the shared skill library and `/skills`.
- [docs/mcp.md](docs/mcp.md) — tools from MCP servers, declared once and named like any other.
- [crucible: mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md) — the engine as an MCP server for an agent outside (a library gateway).
- [docs/tasks.md](docs/tasks.md) — scheduled and recurring work, and why a run didn't happen.
- [docs/secrets.md](docs/secrets.md) — credentials an agent can use but never read.
- [docs/connections.md](docs/connections.md) — people's own accounts at an OAuth provider, for tools acting as them.
- [docs/security.md](docs/security.md) — the boundaries, where data and credentials go, the hardening checklist ([SECURITY.md](SECURITY.md): reporting a vulnerability).
- [docs/gvisor.md](docs/gvisor.md) — a gVisor sandbox per runtime process instead of Landlock rules, and gVisor around a Kubernetes pod.
- [docs/browsing.md](docs/browsing.md) — a real browser the agents drive, and what isolates it.
- [docs/agent-containers.md](docs/agent-containers.md) — a container per agent, and what that isolates.
- [crucible: tool-trace.md](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md) — the progress message a turn running tools shows, and the button that lists the calls afterwards.
- [crucible: telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md) — what the engine tells about itself as events: turns with tokens and cost, tool calls, cards, MCP, tasks, the engine's state; as traces to Phoenix, Langfuse and the like.
- [docs/files.md](docs/files.md) — files and photos, in both directions.
- [docs/commands.md](docs/commands.md) — slash commands, shortcuts and reactions as commands, and how to answer one privately.
- [crucible: ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md) — plug your own service in over WebSocket.
- [crucible: http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md) — the request/turn HTTP API for programs that cannot hold a socket.
- [docs/storage.md](docs/storage.md) — where the engine's state lives, and what a backend does not move.
- [docs/configuration.md](docs/configuration.md) — every `.env` / config knob.
- [docs/runtime-notes.md](docs/runtime-notes.md) — what the engine passes to each runtime (`pi`, Claude Code, Codex, Antigravity) and the facts it relies on.
- [docs/troubleshooting.md](docs/troubleshooting.md) — common issues and how to diagnose them.

The `docs/` tree — and the library's pages, which are copied
from its release into `docs/crucible` — is deliberately also a runtime knowledge base: the bundled `support` agent reads
it to answer questions about the engine and build agents.

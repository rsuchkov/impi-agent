# impi docs

Documentation for the impi engine — and, deliberately, a knowledge base the
engine's own **support** agent reads at runtime (its environment carries
`IMPI_ROOT`, so it looks here under `$IMPI_ROOT/docs`).

Entries are concise and task-oriented — they are read by an agent, not only by
people. Keep them accurate to the code.

The pages about the library the engine is built on — its architecture,
building an application on it, the http, ws and MCP gateways, telemetry, the
tool trace — live with the library, in its own repository
([impi-lab/crucible](https://github.com/impi-lab/crucible)). They are indexed
here with the rest, by their address there. The engine's image carries a copy
for the support agent, of the version the engine runs on: a link to
`https://github.com/impi-lab/crucible/blob/main/docs/<page>` is the file
`$IMPI_ROOT/docs/crucible/<page>` inside the engine (in a source checkout,
after `make library-pages`). The link shows the newest page; the one for a
given version is under its tag (`…/blob/v<version>/docs/<page>`), and that is
what there is to read on the operator's host (`impi escape`), which has no copy.

- **[architecture.md](https://github.com/impi-lab/crucible/blob/main/docs/architecture.md)** — how the engine works: the
  library and the applications' packages, the layers and their boundaries, the `pi` runtime, gateways, tools,
  interactivity, and the request flows end to end.
- **[creating-agents.md](creating-agents.md)** — write and register an agent:
  the `agent.yaml` schema, `SYSTEM.md`, tool gating, skills, the widget/form
  control types per platform, and how to apply changes (restart vs reload).
- **[skills.md](skills.md)** — the shared skill library: installing from a
  directory or a repository, giving skills to agents, `/skills`, and what
  carries over from other tools' skill formats.
- **[telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md)** — what the engine tells about itself, as
  events: turns with the model and tokens, tool calls, cards, MCP, tasks,
  connections, the engine's state; the `Telemetry` port, `impi`'s log
  receiver and the OTLP trace exporter (Phoenix, Langfuse).
- **[mcp.md](mcp.md)** — tools from MCP servers, a person's file as an argument: declaring one with `impi mcp
  add`, the pinned snapshot and trust, confirmations, a person's token in a
  header, what is not supported.
- **[tasks.md](tasks.md)** — scheduled and recurring work: writing a schedule,
  the run modes, what happens to a missed or failed run, and how to tell
  whether the scheduler is alive.
- **[secrets.md](secrets.md)** — credentials an agent can use but never read:
  the approval card, policies and time-boxed windows, the ledger, and an honest
  account of what the broker protects against and what it doesn't.
- **[security.md](security.md)** — what the engine protects and what it does
  not: the five boundaries, where data and credentials go and for how long,
  what an agent with a shell can reach in each deployment shape, the hardening
  checklist, and the known limits.
- **[gvisor.md](gvisor.md)** — the other confinement mechanism: a gVisor
  sandbox per runtime process instead of Landlock rules — what it adds, what
  it costs, where it does not start, and what gVisor around a whole
  Kubernetes pod does and does not keep apart.
- **[browsing.md](browsing.md)** — a real browser the agents drive: what the
  empty profile and the separate network buy, what the tool's own checks do not,
  the limits (no downloads, one browser shared by every agent), and how to turn
  it on in a deployment that already runs.
- **[agent-containers.md](agent-containers.md)** — a container per agent: what
  the isolation buys, how to give one agent a JDK, what it costs (a container
  each, and creating an agent from chat no longer finishing in chat), and the
  migration that is not optional.
- **[storage.md](storage.md)** — where the engine's state lives: the inventory
  (a SQLite file by default; PostgreSQL, MySQL or MongoDB optionally) versus conversation memory, which is
  the runtime's own files and does not move; how to switch, and what a switch
  does not carry across.
- **[connections.md](connections.md)** — people's own accounts at an OAuth
  provider (GitLab, or any standard one), or at a system with no OAuth where
  they enter a credential of their own, connected once in a direct message
  and used by tools acting as them: setting a provider up, the panel, the
  tools, keys and their rotation, and what it does not do yet.
- **[tool-trace.md](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md)** — the progress message a turn running
  tools shows (its steps, what it is on), the button that lists the calls
  afterwards (`TOOL_TRACE_AFTER=button`): what it shows (arguments and outcomes), what it never
  shows (results), and why.
- **[files.md](files.md)** — files and photos: what happens to an attachment on
  its way to the agent, where files are kept, the per-platform requirements, and
  the size/retention limits.
- **[commands.md](commands.md)** — slash commands, message shortcuts and emoji
  reactions as commands: how a command becomes an ordinary turn, per-platform
  setup (Mattermost / Slack), and the pattern for private, deterministic
  results (a handler beside the agent).
- **[ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md)** — the WebSocket gateway for your own client
  services: the frame protocol (a reply per turn, or protocol 2: the turn
  followed whole, deltas, catch-up, live cards), the working folder,
  conversation isolation, a minimal client.
- **[http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md)** — the request/turn HTTP API for programs
  that cannot hold a socket: turns, journals, busy, idempotent submits, cards.
- **[mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)** — the engine as an MCP server for an
  agent on the outside (a library gateway, not run by `impi`): a person signs
  in and consents, the client's token, `ask_agent` and the application's
  tools, conversations by handle, tasks, the read and act doors.
- **[configuration.md](configuration.md)** — every configuration knob: the `.env`
  variables, their defaults, and what reads them.
- **[installation.md](installation.md)** — deploying the engine in containers:
  the one-line installer, what it puts where, and the `impi` wrapper.
- **[runtime-notes.md](runtime-notes.md)** — what the engine passes to each
  runtime and the behaviours it relies on: `pi` (provider/model resolution,
  tools, skills), Claude Code and Codex through their ACP adapters, and Antigravity (the
  session, the agent's home, signing in).
- **[troubleshooting.md](troubleshooting.md)** — common issues and how to diagnose
  them (logs, reload, session cleanup, callback networking).
- **[building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)** — for developers: the composition
  pattern for building your own app on the `crucible` library (wiring helpers, a
  minimal skeleton).

For the project overview and quickstart, see the repository
[`README.md`](../README.md). For the reusable library, see
[the library's README](https://github.com/impi-lab/crucible/blob/main/README.md).

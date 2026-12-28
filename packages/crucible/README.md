# crucible

A reusable agent-runtime library over coding-agent runtimes — the
[`pi`](https://github.com/earendil-works/pi) coding agent, and Claude Code and
Codex through their [ACP](https://agentclientprotocol.com) adapters: platform gateways,
a subprocess runtime driver per runtime, typed tools, and interactivity
(widgets/forms) — all built against neutral ports so an application can swap
any concrete without touching the rest.

crucible knows nothing about any specific application. The multi-agent app
[`impi`](../impi) is the reference consumer: it composes crucible's pieces from
its own settings into a running engine. [`ward`](../ward), the secret broker, is
the second and much smaller one — a chat client, the approval primitive, a
receiver and a store, and no runtime at all.

## Installing

`pip install crucible` brings the engine's own transports (ws, http, mcp),
both runtime drivers, the tools and the SQLite store. The rest are extras:

| Extra | Brings |
|---|---|
| `slack` | the Slack gateway (Bolt, the Slack SDK) |
| `mattermost` | the Mattermost gateway (`mattermostautodriver`) |
| `mongo`, `postgres`, `mysql` | another store backend's driver |
| `connections` | people's own accounts at a provider (sealing) |
| `run-python` | `run_python`'s interpreter (Monty) |
| `otel` | telemetry as OTLP spans |

`import crucible.gateways` loads no chat platform: an application that runs
an agent on Slack without `crucible[slack]` fails when that agent's gateway
is built (`the slack gateway needs crucible[slack]: pip install
'crucible[slack]' (…)`). `impi` and `ward` depend on
`crucible[slack,mattermost]`.

## What's inside

| Area | Package | Responsibility |
|---|---|---|
| Ports | `crucible.ports.agent`, `crucible.ports.chat`, `crucible.ports.connections`, `crucible.ports.telemetry` | The Protocol contracts everything depends on (no implementations). |
| Runtime | `crucible.runtimes.pi` | Drives `pi --mode rpc` over line-delimited JSON, one subprocess per conversation. |
| Runtime | `crucible.runtimes.acp` | Drives any program speaking the Agent Client Protocol over its stdio — Claude Code through `claude-agent-acp`, Codex through `codex-acp` — one subprocess per conversation, the engine's tools reached at the tool server as an MCP server. |
| Runtime, shared | `crucible.runtimes.common` | What the drivers share and neither owns: the session pool, a turn's limits, memory and home layout, the child process, environment and scope. |
| Gateways | `crucible.gateways` | The platform adapters (`mattermost`, `slack`) — the only code that imports a platform SDK, each SDK an extra (`crucible[mattermost]`, `crucible[slack]`) loaded the first time an agent is given that gateway — and three for your own programs: `ws` (a duplex socket; with protocol 2 the turn followed whole, deltas included), `http` (a request/turn API) and `mcp` (the engine as an MCP server for an agent outside), which share one journal vocabulary (`crucible.gateways.journal`). |
| Flows | `crucible.flows` | Conversation orchestration: `AgentFlow` (a batch → one reply), `MessageCoalescer`. |
| Tools | `crucible.tools` | The typed-tool framework: an explicit registry (`build_registry` over the modules the root names, `@tool` marking what each offers), capability gating, an HTTP tool-server. |
| Interactions | `crucible.interactions` | The widget/form callback machinery (dispatcher, receiver, UI bridge). Stateless: reads an `AgentPresence` the app owns. |
| Approvals | `crucible.approvals` | Asking a human: who may answer, once / for a window / deny, and the containment that keeps a card's content from forging its structure. A leaf — it imports only the chat vocabulary and `containment`. |
| Store | `crucible.store` | Persistence for sessions, interactions, forms, scheduled tasks, approval windows, the decision ledger and people's connected accounts. A port with two backends — the relational store (SQLAlchemy Core: a SQLite file, or PostgreSQL or MySQL on a server; `crucible[postgres]`, `crucible[mysql]` for their drivers) or MongoDB — chosen with `open_store`. |
| Connections | `crucible.connections` | People's own accounts at an OAuth provider: connect once (PKCE, a single-use link), tokens sealed at rest, refreshed once across replicas, handed to a tool acting for that person. The callback page on a listener of its own. `crucible[connections]`. |
| Scheduler | `crucible.scheduler` | One ticker over the task tables: cron and one-shot runs, through ports. |
| Skills | `crucible.skills` | The shared skill library as a plain file store. |
| Programs | `crucible.python_runs`, `crucible.python_worker` | `run_python`: a program the model writes (Python, run by Monty in a confined worker — `crucible-confined-monty`, the `python_worker` module, starts it) that calls the agent's read-only tools through the runner and hands back what it computed. `crucible[run-python]`. |
| Attachments | `crucible.attachments` | Incoming and outgoing files as a plain file store, and each conversation's stash of values too long to hand the model. |
| Profiles | `crucible.profiles` | Load agent profiles from a directory into neutral `AgentSpec`s. |
| Config | `crucible.config` | `Settings` (pydantic-settings); no module-level singleton. |

## The ports (the abstraction surface)

An application depends only on these; concretes are swappable behind them.

**Agent ports** (`crucible.ports.agent`):
- `AgentRuntime` — drives an agent over a conversation (`run_stateful` /
  `run_stateless`, session lifecycle, `drop_agent_sessions` for hot-reload).
- `AgentSpec` — one agent's neutral, runtime-agnostic config (the machine half of
  its profile). Names no backend.
- `AgentProfile` — an opaque per-agent runtime config a flow holds and passes to
  the runtime untouched.
- `UiBridge` — surface a runtime's mid-turn confirm/select/input to a human.
- `BuiltinConfirmation` — ask a person whether a call of one of the
  runtime's own built-in tools may run (`AgentSpec.builtins_to_confirm`); the tool gate
  answers it (`crucible.interactions.builtin_gate.BuiltinCallGate`).
- `session_control` — a runtime's session modes and its own commands, handed
  to a client when the profile says so (`AgentSpec.session_control`, off by
  default: a mode in which the runtime stops asking is one in which the
  engine is not asked either): `SessionModes`, `CommandsAvailable`,
  `ModeSetter`, `ModeRefused`.
- `SessionNotes` (`session_notes`) — where a runtime driver notes the id a
  runtime resumes a conversation's session by and the mode a client chose;
  every `Store` is one, keeping the note on the conversation's record.

**Chat ports** (`crucible.ports.chat`):
- `ChatClient` — the agent's outbound platform surface: replies, reactions,
  backfill, one message by id (`get_post`), files (`post_files`), and the interactive-widget verbs (post
  buttons, open a modal).
- `Gateway` — one agent's connection to one platform (`login`/`run`/`stop`).
- `ChatAdmin` — platform-neutral channel administration used by tools.
- `InteractionService` — what a tool calls to run a widget/form round-trip
  (`ask`, `open_form`): resolve the conversation, register the pending
  interaction, post, and match the callback later.
- `FileService` — what a tool calls to send a file into the conversation the
  turn runs in; it also owns which directories an agent may read from.
- `MessageReader` — what a tool calls to read one message of the turn's
  conversation whole (`read_message`).
- `MessageSink` / `Flow` — where a gateway hands an incoming message; a flow
  answers with a `TurnOutcome`, which is how the scheduler learns whether the
  turn it started actually worked.
- `TaskService` (`crucible.ports.tasks`) — what a tool calls to schedule work
  for later, or to watch for something until it happens.
- `AgentDirectory` — who our agents are (for dispatch decisions).
- `Telemetry` (`crucible.ports.telemetry`) — `record(event)`: where the
  engine's events (a turn ended, a tool called, a card answered, …) go; the
  application's receiver, tied to no exporter.
- `types` — the neutral vocabulary (`ConversationRef`, `IncomingMessage`,
  `Attachment`, `OutgoingFile`, `Action`, `Form`, …),
  including the control types a form may use (`FIELD_TYPES`) and the widget kinds
  (`ACTION_KINDS`); each adapter maps them onto its own platform's elements.

## Layer boundaries

The dependency direction is enforced mechanically by import-linter (`make lint`).
The rules, in plain terms:

- The library never imports an application, and the applications never import
  each other.
- **Asking a human is a leaf** — the approval primitive knows only the chat
  vocabulary and the containment helpers, no other layer, so a tool call and a
  request for a credential can both use it.
- The **core is platform-blind** — only the gateway adapters (and the app's
  composition root) may import a chat-platform SDK.
- A **gateway** depends on chat ports only — not the runtime, flows, store, or profiles.
- A **runtime driver** (`pi`, `acp`) depends only on the agent ports and on what the drivers share (`runtimes.common`); neither names the other.
- **chat ports are a pure vocabulary** — a leaf that depends on no other layer.
- **flows** work only through ports, never concretes.
- The **tool layer** and the **interactions layer** depend on ports + store, never
  on a gateway, the runtime, or a platform SDK.
- **profile loading is runtime-agnostic** — it produces a neutral `AgentSpec`; the
  runtime maps that onto its own profile.

## Composing it (how `impi` does it)

An application wires the concretes together in one place (its composition root).
Sketch:

```python
sessions = open_store(backend, name=db_name, url=db_url)  # sqlite | sql | mongo
runtime  = PiRuntime(pi_bin=..., extra_extensions=[EXTENSION_PATH, ...], ui_bridge=...)
store    = CompositeProfileStore([FsProfileStore(agents_dir), FsProfileStore(builtin_dir)])
for spec in store.list():
    profile   = build_pi_profile(spec)                 # AgentSpec -> the pi driver's profile
    flow      = AgentFlow(runtime, profile, sessions, agent_name=spec.name,
                          posting_tools=[...])              # the tools whose call reaches the person
    coalescer = MessageCoalescer(flow)
    gateway   = MattermostGateway(driver, coalescer, chat, ...)  # or SlackGateway
```

crucible also ships cohesive **wiring helpers** — `GatewayFactory`,
`InteractionWiring`, `ToolWiring` — that assemble the common combinations from
neutral config, so the app's composition root stays short. The app decides which
concretes to build and how to gate each agent's tools. See
[docs/building-an-app.md](../../docs/building-an-app.md) for the pattern and a
skeleton, and `impi/app.py` (`build_app`) for the full reference.

## Runtime-backend seam

Two drivers implement `AgentRuntime` (`crucible.runtimes.pi`,
`crucible.runtimes.acp`). Which one runs an agent is the application's to say:
a profile's `runtime.kind` reaches `AgentSpec.runtime`, and the composition
root routes by it — one `SessionPool` shared by both, turns by the profile's
type, memory questions by the agent (`impi/runtimes.py` is the reference).
The library knows the words only at its settings boundary (`config/runtime.py`); an
app depends on the `AgentRuntime` port and names a driver in its root alone.

## Status

crucible was extracted from `impi` and lives in this workspace for now; it is
structured to become its own package/repository. It has no dependency on `impi`
(enforced), so it can be lifted out cleanly.

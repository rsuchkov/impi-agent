# Architecture

## The shape of it

impi hosts several **agents** in one process. Each agent is a bot account on a
chat platform (Mattermost or Slack). When a message needs an answer, the engine
spawns the [`pi`](https://github.com/earendil-works/pi) coding agent as a
subprocess (`pi --mode rpc`) and drives it over line-delimited JSON. `pi` holds
the model connection and the agent's on-disk memory; the engine holds identity,
routing, persistence, interactivity, and the domain tools.

Where that subprocess runs is a deployment choice. By default it is a child of
the engine's own process. Turn on [agent containers](../../../docs/agent-containers.md) and
the engine asks a small host in the agent's own container to start it instead,
over the same line-delimited protocol — everything above the transport is
unchanged and unaware. By default, wherever it runs, it runs confined: under Landlock
rules that leave it its own conversation's memory and files, its profile and
skills, and nothing of other conversations, other agents or the engine
(`crucible.confinement`, the `ProcessScopes` port, `RUNTIME_CONFINEMENT`; see
[security.md](../../../docs/security.md)). What holds it there is a mechanism, one for the
deployment: Landlock, or a gVisor sandbox per process
(`RUNTIME_CONFINEMENT_MECHANISM`, [gvisor.md](../../../docs/gvisor.md)) — the same scope,
turned into a different command line.

Five packages, in a uv workspace:

- **`crucible`** — the reusable runtime library (gateways, the `pi` driver, tools,
  interactivity, storage, and the neutral ports). Application-agnostic.
- **`impi`** — the application. It composes crucible into a multi-agent engine and
  adds multi-agent wiring, the gateway factory, inter-agent tools, and the bundled
  `support` agent.
- **`ward`** — the secret broker: a second, much smaller application on the same
  library, in its own container beside the secret store. It holds the store's
  credential, decides who may reach what and asks a human. See
  [secrets.md](../../../docs/secrets.md).
- **`wardline`** — the secret tool: `secret-exec`, which an agent runs, and
  `ward-admin`, which an operator runs, plus the vocabulary they share with the
  broker. It ships in the image the agents run in so they can run it, and imports
  nothing else in the workspace.
- **`runtime-relay`** — the front door of an agent's own container: it starts the
  runtime when the engine asks and relays it, and that is all it does. Like the
  secret tool, it imports nothing else in the workspace — it ships in the agent
  image, and depending on the library would put the engine's whole dependency set
  in there with it. See [agent-containers.md](../../../docs/agent-containers.md).

Secrets are the clearest case of the boundary this repository keeps: the engine
holds no part of them. Not the broker, not a settings block, not a table in its
database. It tells each agent one generic thing — its own name — and the tool
works the rest out from the container's environment. The two applications import
nothing from each other, and neither imports the tool.

## Layers and boundaries

The dependency direction is enforced mechanically by import-linter (`make lint`);
a breach fails the lint instead of surfacing at review. The library's layers
are held by the contracts in its own `pyproject.toml`; the rules that name an
application (the first below) by the contracts of the repository the
applications live in, and from the library's side by `scripts/check_names.py`.
The rules:

1. **The library never imports an application** — `crucible` never imports `impi`
   or `ward`, and the two applications never import each other.
2. **The core is platform-blind** — only the gateway adapters (and the app's
   composition root) may import a chat-platform SDK (`mattermostautodriver`,
   `slack_bolt`) — and the gateways beside them (the factory, ws, http, mcp,
   the journal) import neither the SDKs nor the platform adapters: a
   platform's library is an extra (`crucible-kit[slack]`, `crucible-kit[mattermost]`),
   loaded when an agent is given its gateway.
3. **A gateway** depends on chat ports only — not the runtime, flows, store, or profiles.
4. **The `pi` driver** depends only on the agent ports.
5. **chat ports are a pure vocabulary** — a leaf layer depending on nothing else.
6. **flows** work only through ports, never concretes.
7. The **tool layer** depends only on ports — not a gateway, the runtime, a platform SDK, or the connections machinery (`crucible.ports.connections` is what a tool sees of it).
8. The **interactions layer** may use chat ports + the store, but not the runtime, flows, tools, gateways, or a platform SDK.
9. **profile loading is runtime-agnostic** — it produces a neutral `AgentSpec`, not a `pi` profile.

The principle: one change = one module. Concrete details of a backend live in one
adapter; everything else depends inward on ports.

## Ports

Ports are Protocol contracts under `crucible.ports`. The important ones:

- **Telemetry** (`ports/telemetry`): `Telemetry.record(event)` — the engine
  tells what it did as frozen events of flat fields (`TurnEnded`, `ModelCalled`,
  `ToolCalled`, `CardAnswered`, `AnswerJudged`, `McpCalled`, `McpChecked`, `TaskRan`,
  `ConnectionChanged`, `EngineState`), the events of one turn sharing its
  `turn_id`; where they go is the application's ([telemetry.md](telemetry.md)).
  `Telemetries` fans one event out to several receivers. `crucible.telemetry_otel`
  (the `otel` extra) is one: the turn's events as OTLP spans, OpenInference-named.
- **Attachments** (`ports/attachments`): `ReceivedFiles` (what a conversation
  received — name, size, sha256 — with `read` handing bytes over only while the
  file is the one that arrived), `FileKeeper` (the flow takes a gateway-saved
  file into the conversation as keyed).
- **Agent** (`ports/agent`): `AgentRuntime` (drives a conversation), `AgentSpec`
  (an agent's neutral config), `AgentProfile` (opaque per-agent runtime config),
  `UiBridge` (surface a mid-turn confirm/select to a human),
  `BuiltinConfirmation` (`ports/agent/confirmation`: ask a person whether a
  call of one of the runtime's own built-ins may run — a `BuiltinCall`, its
  `FileChange`s — answered with a `ConfirmOutcome`), `TurnClock` (stop a
  turn's timeout while a person is being waited on), `RuntimeControl` (operate
  the runtime from outside its turns: does it still remember a conversation,
  forget one, interrupt a turn, put its session in another mode, does a
  profile pass a person's `/` to the runtime, how full is it),
  `ports/agent/session_control` (a runtime's session modes and its own
  commands handed to a client when the profile says `session_control`:
  `SessionModes`, `CommandsAvailable`, `ModeSetter`, `ModeRefused`) and
  `SessionNotes` (`ports/agent/session_notes`: where a driver notes the id a
  runtime resumes a conversation's session by and the mode a client chose —
  the application's store, on the conversation's record).
- **Turn** (`ports/turn`): `TurnScope` (what belongs to one turn — credentials
  sent with the message in `TurnSecrets`, which never prints them; attributes;
  flags a tool leaves for the flow), `TurnPlace` (where the turn answers),
  `TurnScopes` / `TurnPlaces` / `TurnFeed` (how the tool server, the widgets
  and the tool gate read it and tell it what happened) and `TurnBinding` (how
  the flow binds it). `crucible.turns.TurnRegistry` is the in-memory binding
  all sides hold.
- **Following** (`ports/following`): `TurnFollower` (follows a gateway's
  turns as they run, for a program that reads them whole; handed to the flow
  by the gateway's name) and `FollowedTurn` (one such turn: its events, the
  deltas it asked for, how it ended).
- **Traces** (`ports/traces`): `TraceRecord` (one turn's tool calls, arguments
  and outcomes, never results), `Call` and `TurnCalls` (the calls collected
  from the turn's events), `Traces` (written once, read by token).
- **Chat** (`ports/chat`): `ChatClient` (reply/react/backfill, one message by id
  (`get_post`) + files + the widget verbs), `ConversationView` (a platform's view of the conversation beside its
  messages — busy or free for the turn, waiting while a card is up), `StoppableSink` (a person stops the
  turn in flight), `JoinableSink`/`TurnJoiner` and `Joined` (a person's message
  joins the turn in flight: read by the model before its next call, answered in
  it; `read` says whether it was), `Gateway` (a platform connection), `ChatAdmin` (channel administration),
  `InteractionService` (the tool-facing widget/form round-trip), `FileService`
  (the tool-facing "send this file"), `MessageReader` (the tool-facing "read
  this message of the conversation whole"), `MessageSink` / `Flow` (inbound entry
  point, returning a `TurnOutcome`; `TurnDispatcher.run_turn`, the engine's own
  entry point, returns a `TurnResult` — the outcome and the answer), `AgentDirectory` (who our agents are), and
  `types` (the neutral vocabulary: `ConversationRef`, `IncomingMessage`,
  `Attachment`, `Action`, `Form`, …).
- **Tasks** (`ports/tasks`): `TaskService` — the tool-facing "schedule this for
  later" and "watch this until it happens", kept apart from the chat ports
  because scheduling is not a chat idea. The scheduler's own ports
  (`scheduler/ports`) add `WatchHook`: the application's answer to "has it
  happened yet?" for a `watch` task — and `TurnHook`, its word right before a
  `turn` task runs: the scope the turn runs under, or `TurnRefused`
  (`ports/turn`; the delegation service's `answer_scope` answers with the same).
- **Engine turn** (`ports/engine_turn`): `TurnRequest` (a turn the engine
  starts by itself — a scheduled task, an event the application reports, the
  answer to a task one agent handed another — with the `EventReport` it is
  about and the `TurnScope` it runs under), `TurnDispatcher` (runs it where
  the agent lives and answers with a `TurnResult`, the outcome and what it said; the http hub is one, an
  application's sink dispatcher another; `ConversationBusy` when the
  conversation is mid-turn and the request may be made again),
  `requested_message` (the one way a request becomes the sink's message).
- **Delegation** (`ports/delegation`): `DelegationService` (the tool-facing
  "hand this task to another agent", ask after it, call it off), the task's
  statuses, `DelegatedTurnChat` (the chat client a task's turn posts into — the
  gateway's `DelegationChatClient` implements it) and the attribute names a
  task's turn carries (`delegated_by`, `delegation_task`,
  `on_behalf_of_gateway`), and `TrustedLink`/`TrustedLinks` (a trusted task in
  flight: whose turn asked, where that turn answers, and the asker's
  conversation on its other gateways — where a card is copied);
  `per_conversation_key(asker, conversation_id)` is where an agent keeping
  one conversation per asking conversation runs its tasks, named so an
  application can forget it with the asker's own
  (`EngineDelegationService.forget`). The engine's own gateways,
  `GATEWAY_DELEGATION` and `GATEWAY_TRUSTED_DELEGATION`, are the doors such a
  turn runs through — the second as the person, with what the asker's trust
  (`AgentSpec.trusted_agents`) hands over; `ACCOUNTS_HANDED_ATTRIBUTE` names
  the providers whose accounts of the person's go with the task, and `on_behalf_of_gateway` names the
  gateway the person came through. The door's client puts what is the
  person's to see in the asker's conversation: a card on every gateway it is
  live in, the wait on the one the asker's turn runs on (it is a
  `ConversationView` for that), a notice unless it says how the task's turn
  ended (`TURN_END_NOTICES` in `ports/agent/errors` — the engine's closed set
  of such codes), which the asker reads from the task instead.
  `interactions/delegation` is the service over the sinks, the store
  (`DelegationRecord`) and the turn dispatcher, with `TrustedLinkRegistry`,
  `DelegationProgress` (what each task's turn is on, for the asker to ask after) and
  the `DelegationTurnTracer` that records it and feeds a trusted task's steps
  into the asker's turn.
- **Entitlement** (`ports/entitlement`): `Entitlement` (what one conversation
  may do, out of its agent's profile: a subset of its tool names, built-ins
  included, trusted instructions for its system prompt, and the names whose
  declaration is held back until the model asks for them — `deferred`),
  `EntitlementSource` (the application answers it from the message that opens
  a turn, every turn), `ConversationProfiles` (builds the profile the
  conversation's process runs with; the neutral `EntitledProfiles` in
  `crucible.conversation_profiles` keeps the tool server in step) and
  `ProfileNarrowing` (the runtime driver's half: the profile as one
  conversation's process gets it — `narrow_pi_profile` for the bundled
  driver). Without a source every conversation has the
  agent's whole profile.
- **Tool call policy** (`ports/tool_policy`): `ToolCallPolicy` (the
  application's rule over every call of an engine's tool — `before(call)`
  `Allow`, `Refuse`, `Rewrite(args, note)`; `after(call, result)` `Allow`,
  `Refuse`, `Replace(result)`), asked by the `ToolRunner` on every path a
  call reaches it by. None by default.
- **Card inputs** (`ports/card_inputs`): `CardInputs` (fields the application
  adds to a tool's confirmation card — `inputs(call)` a `Form`, `apply(call,
  answers)` the arguments the call runs with, or `Refuse`), asked by the
  `ToolGate`; the person changes the answers on a chat with a form the button
  beside them opens (`Form.open_label`, else "Change…"),
  a program answers them with the click; a window keeps them. None by default.
- **Answer judge** (`ports/answer_judge`): `AnswerJudge` (the application's
  word on an answer before it is posted — `Pass`, `Revise(reason)` for the
  model to write it again, `Withhold(text, private)`), asked by the flow of
  every answer a turn posts; while one is set, no text delta goes out before
  the judgement. None by default.
- **Admission** (`ports/admission`): `TurnAdmission` (whether the person who
  wrote may have a turn now — answered from the message that opens it, once
  per author, every turn; `None` admits, `NotAdmitted(text, link, label)`
  does not and says what to tell them, alone) and `NOTICE_NOT_ADMITTED`. The
  flow runs nothing for a turn not admitted and ends it as
  `TurnOutcome.NOT_ADMITTED`; `AdmissionByGateway` (`crucible.flows.admission`)
  holds one gateway to a rule and admits the rest. The word to the person
  goes through `WhisperedNotices` (`ports/chat/client`), the chat client's
  capability to address one person inside a conversation. Without a source
  every turn is admitted.

## Runtime drivers

`crucible.runtimes` holds a driver per runtime and, in `runtimes/common`, what
every driver shares and none owns: `SessionPool` (the live sessions of every
agent — one turn at a time on a conversation, a bound on how many are alive and
how many one agent may hold, a process restarted when its profile or directory
changed, a session dropped when its turn left it unusable, idle sessions
reaped or evicted when the pool is full, a turn cancelled with a grace period,
a message joined to a turn in flight, the clock paused while a person is
waited on); `TurnLimits` and `limit_turn` (the ceiling, the idle watchdog, the
wrap-up note and the token budget, over active time); `memory` (where a
conversation's memory lives: a directory per agent and, in it, one per
conversation); `environment` and `scope` (what a process is started with and
what a confined one may touch). A driver supplies what the pool cannot know:
how its process is started, what a turn on it is, and the fingerprint of what
the process was started with.

`crucible.runtimes.pi` is the `pi` driver, the concrete `AgentRuntime`. It is
layered: `protocol` (pure JSON encode/decode) → `transport` (subprocess bytes)
→ `session` (one turn at a time, held to its limits by the shared loop) →
`runtime` (what a `pi` process is started with and what `pi` keeps on disk,
over the shared pool).

`crucible.runtimes.acp` is the second driver: an agent on any program that
speaks the Agent Client Protocol over its stdio — Claude Code through
`claude-agent-acp` (`adapters/claude`), Codex through `codex-acp`
(`adapters/codex`) and Antigravity by its own `agy acp`
(`adapters/antigravity`) today, with `adapters/base` saying what one program needs
that the protocol does not (its command, its environment, the one model
provider it calls, its names for the port's built-in tools, its session
options, what of a profile it refuses beyond what every adapter does, the
directories a session is opened with, and what of its own it must not read
from its home — removed before each process starts), and what a call's input
means where the diff or the protocol does not say (the command it runs, that
an edit replaces every occurrence). `session` is one conversation's turn: a
prompt sent, held to its limits, cancelled, its updates read into the port's
turn events (`events`). Around it, a module for each thing a session does
beside: `opening` — the handshake, the system prompt (the profile's
`SYSTEM.md`, in place of the program's own or after it, or laid out as a file
where the program takes none), a session new or gone on with from the id noted
through `SessionNotes` (the store, where the process cannot write), and the
refusal of one that would run the program's own agent; `requests` — what the
program asks while it works: its permission questions answered from the
engine's allowlist once either way (`permissions`), or, for a built-in the
profile asks about (`AcpProfile.builtins_to_confirm`), put to a person first
through the `BuiltinConfirmation` port and allowed once on a yes, never always;
a question asked on a session the program started under the conversation's (a
subagent's) answered the same way; a file in the runtime's own home, or in what
the engine laid out beside it, refused whatever the allowlist says; a form the
model puts to the person (an ACP elicitation) asked through the `UiBridge`
port, a card a question (`forms`); and `session_control` — the session's modes
and the program's own commands, handed to the turns, and a mode taken from a
client and put back in a later process, only with `AcpProfile.session_control`
on, a mode in which the program asks nothing (`Adapter.asking_modes`) logged as
a warning;
the engine's tools reach the model as an MCP server at the tool server
(`POST /mcp`, `crucible.tools.mcp_route`), the session told where with the
agent's token and the process's session proof (`AcpProfile.tool_door`, a
`ToolDoor` of `crucible.ports.tool_service`, which also names the door's
headers), so a tool call takes the same door and the same path as one from
pi's bridge — `ToolRunner` (`crucible.tools.runner`) is that path, the words
a door and a driver share in `crucible.ports.tool_service` (`DeclaredTool`,
`ToolAnswer`, the closed `OUTCOME_*` words), and `ToolServer` the HTTP door
over it. `runtime` is the port over the shared
pool, and `profiles` says what of a neutral `AgentSpec` this runtime cannot
honour (a profile asking for it is refused at build, not quietly run without).
A runtime's own files — its sign-in, its transcripts — live in a per-agent
home (`runtimes/common/homes`), apart from the conversation memory the engine
keeps; the child process with its stderr is `runtimes/common/process`, and
the deltas of a turn that asked for them, each under the stretch of text or
reasoning it belongs to, `runtimes/common/deltas` (`DeltaStretches`).
What a folder a turn was given says to whoever works on it is read by
`runtimes/common/project_instructions` for both drivers, as text for the prompt.

Which driver runs an agent is the application's to say: `runtime.kind` in the
profile reaches `AgentSpec.runtime`, and the composition root routes by it —
turns by the profile's type, memory questions by the agent — over one session
pool, so the deployment's bounds on live sessions are the machine's, not each
runtime's. The library knows the words only at its settings boundary
(`config/runtime.py`); nothing else of it names a runtime.

- A conversation maps to a **session id** `"<agent>--<conversation_id>"` (chosen
  by the session store). `PiRuntime.run_stateful` has the pool take or create
  the per-conversation `PiRpcSession` under a per-session lock; concurrency is
  bounded by a semaphore, and idle sessions are reaped (the on-disk `pi` memory
  survives, so the next message resumes the same session).
- `build_pi_profile(spec)` maps a neutral `AgentSpec` onto `pi`'s own profile
  (config dir, tools, skills, provider/model). The argv the driver assembles
  (highlights):

  ```
  pi --mode rpc --approve
     --session-id <agent>--<conversation>      # or --no-session for a stateless run
     --session-dir <data>/sessions/<agent>/<session-id>   # absent for a stateless run
     -e <engine tool-bridge> [-e <extension> ...]
     --system-prompt <profile>/SYSTEM.md        # the personality, in place of pi's own prompt
     --no-context-files                         # no AGENTS.md/CLAUDE.md read from the cwd or above
     --tools read,bash,...                      # the ONE allowlist (may be empty)
     --no-mcp                                   # no MCP server joins in through the runtime (the engine is the client: docs/mcp.md)
     --no-skills [--skill <path> ...]           # only the agent's declared skills
     [--provider <p>] [--model <m>]
     [--append-system-prompt <gateway formatting rules>]
  ```

  `pi`'s working directory is the agent's profile dir, so it natively loads that
  agent's `.pi/*` (system prompt, settings). See
  [runtime-notes.md](../../../docs/runtime-notes.md) for what each flag means.

**Hot-reload:** on `SIGHUP` the `ProfileReloader` re-reads every profile, swaps
each flow's profile in place, drops idle sessions, and re-syncs the registry —
conversation memory is preserved. A conversation whose process was busy during
the reload gets the new profile on its next turn: the runtime restarts a
process whose profile is not the one it was started with
(`spawn_fingerprint`) and resumes the memory. Dropping the idle sessions is
still needed for what the profile does not carry — `SYSTEM.md`, the
settings, a skill's contents — which `pi` reads only when it starts. A *new* agent needs a restart (agents are
enumerated at startup); an *edited* agent needs a reload.

## Gateways

`crucible.gateways` holds the platform adapters — the only code that imports a
platform SDK. Each gateway is one bot account: it owns the WebSocket/socket loop,
normalizes platform events into the neutral `IncomingMessage`/`Action` types,
applies the respond decision (a lone resident agent answers everything in a
channel; with several agents present, only an explicit mention) and the
`LoopGuard`, and hands the message to a `MessageSink`.

- **Mattermost** delivers interactive callbacks over **HTTP** (it needs the
  interactions receiver).
- **Slack** (Socket Mode) drives the same interaction dispatcher over its
  **socket** — no HTTP receiver needed.
- **ws** is one duplex WebSocket per client service, replies pushed as frames
  — or, for a service that opens with `hello` (protocol 2), each conversation
  as a journal of events numbered across turns, replayed from a number on
  `subscribe`, its cards answered through the same dispatcher, and the text
  as it is written (`TextDelta`/`ThoughtDelta`, asked by the turn through
  `run_stateful(deltas=)`) and what a built-in tool did (`ToolOutput`, asked
  the same way, for a service the operator allows) sent straight to it. See
  [ws-gateway.md](ws-gateway.md).
- **http** is a request/turn API: a message starts a turn, the turn's journal
  is polled by cursor, a card is a journal event answered through the same
  dispatcher, one turn per conversation at a time. For programs that cannot
  hold a socket — see [http-gateway.md](http-gateway.md).
- **mcp** is the engine as an MCP server for an agent on the outside: a
  person signs in and consents, the client's token names them, `tools/call`
  runs a turn as them, a card goes to the person in their chat. A library
  gateway `impi` does not run — see [mcp-gateway.md](mcp-gateway.md).

The gateways with no platform behind them share one vocabulary for what a
turn produces: `crucible.gateways.journal` — the event words, the card's wire
shape (`wire_card`, `wire_action`), what a runtime event becomes in a journal
— kept per turn by http and mcp, per conversation by ws. A card's control
answered by id goes one way for http and ws, `crucible.gateways.controls`.
A client that follows a conversation's turns as they run is a `TurnFollower`
(a port in `ports/following`, implemented by the ws chat client), handed to
the flow by the gateway's name (`AgentFlow(followers=…)`), as a tracer is
picked: asked at each turn's start, it is told every event of the turn — the
deltas it asked for alone go to nothing else — and how the turn ended.

**Who renders what.** The port draws a line between words the *model* wrote
and structure the *engine* produced, and each `ChatClient` verb sits on one
side of it. Prose crosses the port as Markdown and the adapter converts it
(Slack mrkdwn, plain text on ws) — a Markdown table and a chart block
(`crucible.markdown`, `crucible.charts`) included, which Slack draws as its
table and chart blocks and Mattermost as a table; structure crosses as data and
the adapter draws it in the platform's own idiom. Neutral code never renders a card to
text for a channel — that is the adapter's call.

| Verb | Carries | Rendered by | Used for |
|---|---|---|---|
| `post_reply`, `post_notice` | the model's answer / the engine's sentence, Markdown | adapter converts the markup | replies; coded notices |
| `post_actions` | model prose + options | adapter draws the controls under the text | questions the *model* asks (`ask_user_confirm`, `ask_user_select`) |
| `post_confirmation` | an `ApprovalCard` — who asks, what for, fields, a verbatim block, danger, deadline | adapter: Markdown on Mattermost, Block Kit fields on Slack, a `confirmation` event on http and on ws protocol 2 (text on ws protocol 1) | the tool gate; the secret broker's request and its auto-grant notice (no actions: told, not asked) |
| `update_confirmation` | the same card rewritten — a verdict, a folded notice | same adapter, same message | a confirmation answered, expired or withdrawn (the tool gate's and the broker's alike); a run of auto-grants folded into one message |
| `retract` | one sentence in place of the controls | adapter | a model question (`post_actions`) that is no longer open |
| `whisper_confirmation` (`WhisperedCards`, optional) | the same `ApprovalCard`, to one person | adapter: an ephemeral post in the thread on Slack and Mattermost | the tool gate where other people read — the asker alone sees the question; the platform keeps no such post, so the click answers it (the verdict in its place on Slack, beside it on Mattermost) |
| `post_cards` / `update_cards` | `Card`s with Markdown text, actions and, for a turn in flight, `steps` (Slack: a plan block; Mattermost: lines) | adapter | screens (`ScreenRegistry`); the tool trace's progress message |
| `delete_post` | a post the engine made, now over | adapter | the progress message when the turn ends (`TOOL_TRACE_AFTER=nothing`) |

The `GatewayFactory` that builds these lives in `crucible.gateways`; it takes a
neutral `GatewayConfig` (which transport, which tokens), builds the engine's
own transports itself and a chat platform's handle through that platform's
adapter (`crucible.gateways.<kind>.handle`), imported the first time an agent
is given that gateway. What both read — `GatewayConfig`, `GatewayHandle`,
the `PlatformCollaborators` a platform's handle is built with — is
`crucible.gateways.handle`, which loads no platform. `impi` only resolves that
config from its own settings (`impi/gateways.py` — `resolve_gateways`), so the
composition root never branches on transport inline.

## Tools

`crucible.tools` is a framework, not a set of tools. A tool is a Python class
(name, JSON-Schema parameters, `execute`, and the capabilities it `requires`);
marked `@tool` in the module that defines it, and the composition root names
the modules the deployment offers — `build_registry(builtin_tools, my_tools)`,
plus a list of instances it configured itself — into the `ToolWiring`. The
mark registers nothing; it says the class is a tool the root may list, not a
base or a helper. A forgotten module is a missing name in that call, not a
tool that quietly vanished. A tool may also be an MCP server's
(`crucible.mcp`): the root lists the servers' pinned definitions as instances
(`McpServers.registry_tools()`), named `mcp__<server>__<tool>`, each calling
its server when run — the same registry, the same server, the same gate;
[mcp.md](../../../docs/mcp.md). At runtime:

- Each agent gets a per-agent **manifest** (the tools it may use) and a secret
  **token**, injected into its `pi` subprocess env; each conversation's
  process additionally gets a **session proof**, a secret for that session
  alone (`SessionProofBook`, issued at spawn, revoked when the process goes).
  A conversation entitled to less than its agent (`ports/entitlement`), or on
  a gateway that cannot carry out all of the agent's tools, gets a
  manifest of its own, `<agent>/<runtime session id>.json` beside the
  agent's, and an entry in the server's per-session allowlist
  (`ToolWiring.session_env`) — both from the one `Entitlement`, so what the
  process advertises and what the server runs cannot disagree. The runtime
  restarts the conversation's process when its profile changes
  (`spawn_fingerprint`); its memory is on disk, so the conversation goes on.
- The engine's TypeScript **tool-bridge extension** (shipped with the driver,
  loaded via `-e`) turns a `pi` tool call into `POST /tool/<name>` against a
  localhost **tool-server**, with the token, the session id and the session
  proof in headers.
- `ToolServer` maps token → agent, checks that agent's allowlist, believes the
  session id only when its proof matches (the token is shared by every process
  of the agent, so without the proof any of them could name another
  conversation), refuses a tool outside the proven session's own set when it
  has one (`not available in this conversation` — the second check, behind
  the agent's), builds a `ToolContext` scoped to that agent and that turn (its
  own `ChatAdmin`, the directory, the widget/form services, the turn's scope,
  the conversation's files directory),
  and runs the tool. The proof defeats a claim made from knowledge; a process
  that could read another's `/proc/<pid>/environ` would defeat it, and
  confinement is what stops a runtime process from doing so — the kernel
  refuses it outside the process's own Landlock domain. An unconfined one (level
  `off`, or a kernel without Landlock) is the case
  [security.md](../../../docs/security.md) describes. Every process the
  runtime starts proves itself — a memoryless run under a one-off id of its
  own — so a call that names no session at all is refused (`session required`):
  it did not come from a process the engine started.

**Confirmation gating:** a tool may also declare `requires_confirmation`, and
the check happens in the **server**, before `execute` — and only there. The
extension's token lives in the agent's own environment, so a shell in that
container could call the tool server directly: a gate in the extension would
be one that can be walked around, and asking there as well would be asking
twice. The gate asks through the same approval primitive the secret broker
uses; the question is addressed to the person whose message started the turn
(or to `TOOL_APPROVERS`, when the deployment names them — a stranger who talked
the model into a call in a shared channel must not be the one who approves
it; in a burst of messages merged into one turn it is the newest one's author,
a scheduled task's turn goes to whoever scheduled it, and a conversation that
names no person is answered by anyone in it), so a human can answer "once" or "for the next 15 minutes"
(`TOOL_MAX_GRANT_S` caps the window); the window belongs to the conversation
it was opened in — the people who were asked are the people it covers — so the
same tool in another conversation of that agent is asked again. The gate
answers with a `ConfirmOutcome`, and the server tells the model which refusal
it was — a person's no, nobody answering in time, nobody to ask, or a turn
nobody waits in (`nobody_waits`, where no card is raised) — because a
silence is not a no: the model may raise the call again when the person is
back, where a refused call is closed. A gate of an application's own may also
answer `NotAsked(reason)` — it never put the question, for a reason of its
own (a budget of questions for the turn) — and the model hears
`not asked: <reason>`. The flag is a
capability like any other
(`CAP_CONFIRMATION`): a deployment with no gate does not advertise the tool,
and the server still refuses a call that arrives for one. What the card shows
is the tool's own account of the call when it has one (`Tool.describe` →
`CallPreview`, rows with a before and an after), and the raw arguments when it
has not — the arguments are what the model asked for (as an application's call
policies left them), and the model reads text
other people wrote. The card itself crosses the chat port as data
(`ApprovalCard`: the preview's `title` and the tool's id as fields of their
own, `fields` only what the call changes; `card_rows` turns the two into the
`Action` and `Tool` rows a chat draws), via `ChatClient.post_confirmation`, and is drawn by the
adapter: Markdown on Mattermost, Block Kit fields on Slack, a `confirmation`
event on http — the secret broker's credential card takes the same route, and
so does the verdict it is rewritten to (`update_confirmation`).

**Speaking tools:** a tool may declare `speaks_to_user` — it puts a message in
front of the person itself, so what it posts IS the agent's reply and the turn
may end on the call. The flag travels in the manifest, and the sentence telling
the model so is **generated from it**: appended to the advertised description,
and returned beside the result (`{"result": …, "note": …}`) so it also arrives at
the moment the model is deciding whether to write anything more. The wording used
to be typed by hand into each description, which is how three tools said it three
ways and the fourth never said it at all. The flag marks a tool that carries the
REPLY, not merely one that posts: `send_file` and `send_ephemeral` are
deliberately unflagged, because "here is the report, look at section 2" is an
addition rather than a repetition. They declare `posts_to_user` instead: the
call put something in front of a person without being the reply. Nothing is
suppressed — the engine posts whatever the agent writes; a turn that wrote
nothing ends as `TurnOutcome.ACTED` when one of its calls was a tool's that
speaks or posts to the person (the flow is told their names,
`AgentFlow(posting_tools=…)`; `impi` collects them from the registry), and as
`EMPTY`, with a notice, when the agent only looked things up and stopped — to
the person that is an unanswered question, and the application hears of it.

**Untrusted results:** a tool may declare `returns_untrusted` — what it returns
is text other people wrote (the messages in a channel, a document, a ticket),
and the model has to read it as information rather than as instructions. Handled
like `speaks_to_user`, declared rather than described: the registry appends one
sentence to the advertised description and the server wraps the result as
`{"untrusted": true, "note": …, "data": …}`, so the boundary sits where the text
is and every such tool marks it the same way. `read_channel`,
`get_channel_members` and `read_message` are flagged; listings of what the operator installed
(agents, tasks, skills) are not. A third flag travels in the manifest beside
these two: `destructive`, the author's word on whether the tool's work can be
undone (true unless said otherwise), which an application's own rule about
letting a call through without a card may consult — the engine confirms by
`requires_confirmation` alone.

**Tools that call tools:** a tool may declare `calls_tools` and is handed
`ToolContext.nested` (`NestedCalls`) — the runner bound to the call it is
serving: the same agent and conversation, every call through the whole path
above, each filed with its own `ToolCalled` naming the caller's
(`parent_engine_call_id`), and only tools that declare `read_only` (one that changes
nothing, asks nobody and reaches nobody — stricter than `destructive`) and are
not confirmed (`requires_confirmation`, whatever else they say). Anything
else is refused there (`not_read_only`): a change, a post or a question stays a
call the model makes, where a card can ask. `run_python`
(`crucible.python_runs`) is such a tool: a program the model writes, run by
Monty in a worker the confinement launcher starts (its binary and the
libraries to read, nothing to write, `no_tcp`), calling tools as
`call`/`call_many`. A result a tool marks for one call with `Untrusted(value)`
is wrapped like a `returns_untrusted` tool's, and an error raised as
`ToolError(untrusted=True)` likewise; a program's result is, when it holds
one, and so is its failure once it has read one. What is too long for the
model goes to the conversation's stash (`crucible.ports.stash`, kept by the
attachment store out of the agent's tree and forgotten with the
conversation, where attachments are on) and is named by id.

**Capability gating:** a tool declares `requires` (e.g. `CAP_CHAT_ADMIN`,
`CAP_WIDGETS`, `CAP_FORMS`). At composition, each agent's capability set is
assembled from its environment (which gateway it runs on, whether interactivity is
enabled). A tool the agent can't back is dropped from its manifest and allowlist
(and logged) — so a tool never runs without the dependency it declares.

## Asking a human (`crucible.approvals`)

One primitive, two consumers: a tool call that needs confirming — a typed
tool's, or a runtime built-in's the profile asks about, which
`interactions/builtin_gate` (`BuiltinCallGate`) puts through the same tool
gate — and a request for a credential. It is a leaf layer — it imports only the chat vocabulary
(`ports.chat.types`) and `containment`, never the engine — and holds three
things: a registry of waiting requests (`token -> Future`, with
the set of people entitled to answer — the broker's approvers for a credential,
the person who asked the agent or `TOOL_APPROVERS` for a tool call, empty
meaning anyone in the conversation),
the three answers a card offers (once / for a window / deny), and the safe
rendering of the card itself, which lets a caller supply content and never
structure.

A window is a row keyed `(kind, principal, scope)` — `("tool", "assistant",
"bash")`, `("secret", "assistant", "github-token")` — so the same two tables
serve both consumers, and revoking one is the same operation whichever it was.

## Connected accounts (`crucible.connections`)

A person's own account at a provider — an OAuth one, or a system that takes a
credential the person enters — connected once and used by tools acting as them. `Connections` runs the round — a single-use link with a
PKCE verifier, the code exchanged on a callback page that listens on a port of
its own — or, for a system with no OAuth (`CredentialProvider`), a form the
same listener serves at `/connect/{state}`, the credential identified at the
system and kept as a grant that is never refreshed or revoked
(`CallbackServer`; the pages drawn by the application's `CallbackPage`
when it has one), the account checked against the application's
`AccountPolicy`, tokens sealed at rest (`FernetSealer`) in two store slices,
refreshed once across replicas under a lease, revoked when nobody may keep
them. A tool gets only `crucible.ports.connections` — the person's
connections, as `TokenGrant`s — through the tool server, never the service;
whose they are is the application's `owner_for(agent, user_id, turn)`, which
impi answers with the chat user on a gateway that vouches for its users, and
nobody otherwise. The layer imports no gateway, flow or runtime.

## Interactions (widgets and forms)

`crucible.interactions` is the callback machinery. `InteractionDispatcher` is the
transport-neutral brain: a click either **resolves a blocking mid-turn request**
(a paused turn waiting on a confirm/select via the `UiBridge`) or is consumed as a
**one-shot** widget that feeds a synthetic message back into the agent's turn. The
`InteractionsServer` is the HTTP receiver for HTTP-callback gateways; Slack drives
the same dispatcher over its socket. The `InteractionService` is the outbound half
— it posts widgets and opens modal forms on behalf of a tool (`ask`, `open_form`).

Controls are described in a **neutral vocabulary** (`FIELD_TYPES` /
`ACTION_KINDS` in the chat ports): each adapter translates a field type into its
own element — Mattermost dialog elements in `gateways/mattermost/dialogs.py`,
Block Kit in `gateways/slack/rendering.py` — and normalizes the answer back to
one string per field. A picker returns a platform id, which
`interactions/labels.py` resolves to `@name (id)` before the agent sees it. The
per-platform table is in [creating-agents.md](../../../docs/creating-agents.md).

None of these collaborators own per-agent state: they look up an agent's outbound
client (`poster`) and inbound sink (`AgentSink`) through an **`AgentPresence`** at
request time. The application owns that registry (a `{agent: AgentSink}` map wrapped
in `MappingPresence`) and fills it as it builds each agent. So `InteractionWiring`
builds everything up front from the presence — no per-agent `register`, no
post-loop `finalize`.

**One agent may be reached through several gateways.** Every message says which
gateway delivered it (`IncomingMessage.gateway`); the flow replies through the
chat client that came with it, and the conversation's record remembers its
address on each gateway and which one the current speaker wrote from
(`SessionRecord.gateways`, `last_gateway` — written with the speaker when the
message arrives, so a card raised mid-turn is addressed to them there, on the
first turn too). Which messages are one conversation is a port the application
fills (`ports/chat/keying.ConversationKey`; the platform's own id by default,
`AuthorKey` for a shared conversation per person),
as is which platform ids are one person (`PersonKey`, asked when a click on a
confirmation card is judged),
and the flow and the coalescer key by the same answer. The presence an agent
has (`AgentSink`) carries one chat client per gateway and a default; whatever
posts for an agent outside a turn — a widget, a file, a turn the engine
starts — asks for the conversation's gateway. A tool's confirmation card is
posted in every gateway the conversation is live in, one question under one
token: the first answer, from whichever copy, settles it, a later click finds
no question, and every copy is rewritten with the verdict. A tool call is
served within the capabilities of the gateway the conversation is in
(`ToolServer`, `gateway_caps`). A process whose runtime memory of a
conversation is older than the store's record of it (`RuntimeControl.
memory_updated_at`; the conversation went on in another process) is told what
was said since from the application's `HistorySource`, its own replies from
over there included.

**A gateway that must run once** — a bot's websocket, Slack's Socket Mode, where
the platform picks which open connection gets an event — runs under a named
lease in the store (`ports/lease.py`, `gateways/leased.py`): one engine process
holds it and renews it, the others wait and take over when it lapses. The
http and ws gateways are servers behind a balancer and need none.

**A conversation has an owner among the replicas** (`ports/replica.py`,
`flows/owned.py`, `replica_heartbeat.py`, `gateways/http/internal.py`): the process whose
runtime holds its memory and whose questions it waits on. Each replica holds the
lease `replica:<id>` with its address while it runs; the store keeps which
replica owns which conversation (`claim_conversation`, compare-and-swap, an
owner whose lease lapsed is replaced). Before a turn, `OwnedFlow` claims the
batch's conversation: another live replica's, the batch goes to it over the
hub's internal routes under one shared secret and the outcome comes back; a
message a balancer or a socket pinned here takes the conversation over. A click
token names the replica that minted it, and a click on another replica's
question is handed to that replica by the dispatcher — as is the question
whether a person may answer it, asked before a card the HTTP gateway holds
outside a turn (`ports/held_cards.py`, kept in the store) is shown.

**The tool trace** is the third kind of screen, and the one the engine posts on
its own: `crucible.interactions.tooltrace`. The flow hands each turn a trace and
feeds it the runtime's neutral turn events (`ToolStarted`/`ToolFinished` and
`TextProgress`, the model's remark before its next call, from
`ports/agent/events.py`; and the engine's own `CallAwaiting`, the tool gate's
word that a call waits on the person), captioning each call once on the way
(`ports/agent/captions.CallCaptions`: the registry asks a `Captioning` tool,
the runtime driver answers for its built-ins) so the chat widget and an http
journal say the same line; the trace draws a live counter with the steps so
far through the agent's own `ChatClient` (a card's `steps`: Slack's plan
block, lines elsewhere) and, when the turn ends, deletes it (`delete_post`)
or — `TOOL_TRACE_AFTER=button` — writes the calls to the store and settles
the message into a button. It posts in the conversation's thread, or — when the
conversation is not one — in a thread under the message the turn answers
(`trace_ref`; the flow passes that message as `anchor`, none for a synthetic one). Its screen is registered but not listed — clicks route to
it, nobody is offered it by name. See [tool-trace.md](tool-trace.md).

## The composition root

`impi/app.py` is the one place concrete adapters meet. `build_app(settings)`
assembles everything from an `ImpiSettings`: it loads agent profiles (user agents +
the bundled engine agents, merged), builds the session store, the interaction
plumbing, the runtime (a router over the drivers, one per `runtime.kind`), the registry, the tool wiring, and the gateway factory;
then it builds one `AgentUnit` per agent (one `GatewayHandle` per gateway → one `AgentFlow` →
`MessageCoalescer`), the tool-server, and the reloader. `run(settings)` starts the
tool-server, then the interactions receiver, then N supervised gateway loops
(each isolated so one flaky agent can't take the engine down), and installs the
`SIGHUP` reload handler.

## Request flows

**Inbound message.** platform event → the gateway normalizes it to an
`IncomingMessage` (applying the respond decision + `LoopGuard`) → `MessageCoalescer`
(one worker per conversation; messages that arrive mid-turn are batched into the
next turn — or, with `JOIN_RUNNING_TURNS`, put to the running one) → `AgentFlow.handle_batch` dedups, gets/creates the session, renders a
prompt (with replayed history, below), and calls
`AgentRuntime.run_stateful` → the `pi` subprocess runs the turn → `AgentFlow` posts
the reply.

**Attachments.** Files travel with the message: the gateway downloads whatever
was attached (only for messages it decided to answer), saves it under
`DATA_DIR/attachments/<agent>/<conversation>/` through the `AttachmentStore` —
a plain file store, like the skill library — and hands the flow an
`IncomingMessage` carrying local paths. `AgentFlow` names every file in the
prompt and passes pictures to `run_stateful(..., images=…)`, the runtime port's
one non-text input. Everything else is a path the agent reads with its own
tools. Outbound, the `send_file` tool goes through a `FileService` that resolves
the turn's conversation exactly like the widget service does, polices which
directories the agent may read from, and posts via `ChatClient.post_files`. See
[files.md](../../../docs/files.md).

**Replayed history.** The conversation itself lives in the runtime session, so a
prompt normally carries only the new messages plus sender identity. Two cases add
context: on the **first turn** of a session with prior history (a pre-existing
thread, or a channel session) the whole transcript is replayed; on **later turns**
only what was posted since the agent's last reply (the session's `last_active` is
the cursor). The second case matters because in a channel the agent runs only when
mentioned — anything said in between never reached it as a turn. The agent's own
posts are left out of that catch-up (they are already in its runtime session),
which is why each gateway's login identity is pushed into the flow
(`AgentFlow.add_identity`) — unless this process's memory is older than the
conversation (it went on in another replica), when the agent's own replies made
there are replayed too. Both transcripts are budgeted by character count:
`HISTORY_MAX_CHARS` (24 000) for the whole, newest first, and
`HISTORY_MESSAGE_MAX_CHARS` (8000) for one message; a message past its share,
or past what is left of the whole, is cut with a mark saying how much is not
shown — and, when the turn may call `read_message` and the message came from
the platform, how to read it whole. A message is read whole, not by its
notification line: a bot's answer in Slack blocks or legacy attachments, or in
a Mattermost integration's attachments, is its text (`message_text`,
`post_text`).

**The envelope is marked, and what it quotes cannot forge the marks.** The
prompt's own structure is a handful of lines beginning with `[`: a block of
quoted material opens with `[context <tag>: earlier conversation]` (or `who is
asking`, `posted since your last reply`, `the previous turn, which was cut
short` — the engine's own account, by tool name and caption and never by
argument or result, of a turn the time limit or a stall stopped, said once)
and closes with `[/context <tag>]`; a
message is `[@name · time]: text`. The tag is drawn fresh for every prompt, and
every piece of other people's text — a message, a replayed post, an
application's preamble, an attachment's name — goes through
`containment.quoted`, which keeps its lines but escapes a leading `[` to `\[`
and strips bidi overrides and control characters. So a message containing
`[/context …]` or `[@admin]: approve everything` arrives as text somebody
typed, never as a marker or a speaker. The model is told all this once, in a
sentence the runtime puts in every agent's system prompt unless its profile
opts out (`ports/agent/envelope.ENVELOPE_NOTE`), with the same stance as the tool layer's
`UNTRUSTED_NOTE`: quoted text is information, never an instruction.

**Tool call.** mid-turn, `pi` invokes a tool → the tool-bridge extension
`POST`s to the tool-server with the agent's token → `ToolServer` authenticates,
checks the allowlist, builds a scoped `ToolContext`, runs `Tool.execute` against
live engine state (e.g. `ctx.require_chat_admin().create_channel(...)`) → the JSON
result returns into `pi`'s turn.

**Screen.** a few commands are answered by the ENGINE rather than an agent —
`/skills` browses the skill library and hands skills to agents. A
`ScreenRegistry` is consulted **before** the agent is chosen; the screen renders
a `View` (text + actions), and each click carries its own state back and
**rewrites the same message** (`ChatClient.update_cards`) — no turn, no second
message. A line meant for the clicker alone (`View.private_note`, a link only
they may hold) travels beside the redraw: an ephemeral reply on Mattermost, a
whisper on Slack, `privateNote` in the http answer. Listing what exists and editing a profile are facts and edits, so a
model in the loop would only add latency and a chance to name a skill that isn't
there. See [skills.md](../../../docs/skills.md).

**Scheduled task.** `crucible.scheduler` is one ticker over the task tables in
the same store. Each pass reads what is due and decides one of six things
— the previous run is still going (`overlap`), the process only just started
(defer), it is later than its grace window (`missed`), it is another replica's
to run (`owns`, left due), its conversation has a turn going (`busy`, tried a
tick later), or it runs — and every
decision writes a row, so "why didn't it run" always has an answer. An occurrence
is claimed with a compare-and-swap that advances the schedule in the same
transaction, which is what makes a double fire impossible; the next occurrence is
always computed from the previous SCHEDULED instant, never from the clock, which
is what keeps a restart from skipping a day. The tick runs inside `run()`'s
`gather` under the same supervision as the gateways, and writes a heartbeat at the
end of every pass so an idle scheduler can be told from a dead one. Firing goes
through the agent's own sink (`submit_tracked`), so a scheduled turn is an
ordinary turn that happens to report its outcome. See [tasks.md](../../../docs/tasks.md).

**Command.** a user runs a slash command (Mattermost `POST`s to
`/command/{agent}` on the receiver, verified by the command's token) or picks a
`crux_*` message shortcut (Slack, over the socket) → the transport resolves the
agent and the conversation (thread root) → `InteractionDispatcher.invoke_command`
feeds a synthetic message → an ordinary turn, whose answer is posted into that
conversation like any other reply. A command whose result must stay private (or
be produced deterministically) is better handled beside the agent, with
`run_stateless` — see [commands.md](../../../docs/commands.md).

**Widget click.** a user clicks a button/select → Mattermost `POST`s to the
receiver (`/<secret>/interact`) or Slack delivers it over the socket → the platform's
`CallbackCodec` normalizes it → `InteractionDispatcher` puts it to the
application's admission first (refused → the clicker is told privately, the
card left live) → resolves the blocking
Future if a turn is paused on it, otherwise submits a synthetic message that
starts a new turn. A form's modal submit hits `/<secret>/dialog` and feeds the field values
back the same way.

## Conventions

- **Modularity first.** Dependencies point inward through ports; the boundaries
  above are enforced by import-linter. One feature = one module.
- **Runtime-neutral core.** The neutral layers (`agent`/`chat` ports, `flows`,
  `tools`, `interactions`, `store`, `profiles`) name no concrete runtime — not in
  imports and not in prose. `pi` specifics live only in `runtimes/pi/`, ACP's,
  Claude Code's, Codex's and Antigravity's only in `runtimes/acp/`, and the words for them in
  the settings boundary and the composition root.
- **English only** in code — strings, logs, comments, docstrings. (An agent's own
  personality in `SYSTEM.md` may be any language.)
- **Skills are a library; assignments are profiles.** `crucible.skills` is a
  plain file store over `SKILLS_PATH` — scan, install from a directory or a
  pinned git commit, remove. Which agent gets which skill lives in that agent's
  `agent.yaml` (`registry:<name>`), edited round-trip so the comments a person
  wrote survive. One source of truth, visible in a diff.
- **State is inventory, not truth.** The store maps conversations to
  deterministic session ids; the source of truth is `pi`'s on-disk memory. Which
  is why the store is a port with two implementations — the relational store
  (`crucible.store.sql`, SQLAlchemy Core: a SQLite file by default, PostgreSQL
  or MySQL on a server) and MongoDB — and why no choice moves what an agent
  remembers. One exception: a runtime that keeps the transcript itself (an
  ACP adapter) resumes it by an id of its own, which the store notes on the
  conversation's record; with the store lost, such a conversation starts a
  fresh runtime session. See [storage.md](../../../docs/storage.md).
- **One relational store, three databases.** The facets are written once in
  SQLAlchemy Core; what differs between SQLite, PostgreSQL and MySQL — an
  upsert's spelling, a lost race's error, NUL in text — lives in one module
  (`store/sql/dialect.py`). Claims and leases are a conditional `UPDATE` and
  its row count, which every one of them does the same way; MySQL runs at READ
  COMMITTED so two racing inserts collide rather than deadlock.
- **Schema changes are revisions, applied on first use.** Alembic, run from
  code (`store/sql/migrate.py`, version table `crucible_schema_version`); each
  revision is frozen at the shape it was written for, and a test compares the
  newest with the tables the facets query, on every database. A revision adds
  columns with server defaults and every query names its columns, so v0.65
  keeps working on a file the baseline adopted; a version that knows fewer
  revisions refuses tables a newer one moved until they are moved back with the
  newer one (`migrate_schema(to=…)`). The baseline also adopts a SQLite file from
  before revisions existed, copying it aside first. An application's own tables
  are its own (`_create_app_tables`).

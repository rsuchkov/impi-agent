# Building an app on crucible

`crucible` is a kit, not a framework: it gives you the pieces (a runtime driver,
gateways, tools, interactivity, storage) plus a few **wiring helpers** that
assemble the common combinations from neutral config. Your application writes a
**composition root** — a `build_app` that constructs the concretes and a `run`
that starts them. `impi` (`packages/impi/src/impi/app.py`) is the full reference;
this is the shape. For a much smaller one, read `ward`
(`packages/ward/src/ward/app.py`): under two hundred lines that take a chat
client, the approval primitive, the interaction receiver and the store, and no
runtime at all — an app on this library does not have to run agents.

**Installing it.** `pip install crucible-kit` brings the engine's own transports
(ws, http, mcp), the runtime drivers, the tools and SQLite. The rest is an
extra, named when you install: `crucible-kit[slack]` and `crucible-kit[mattermost]`
for the chat platforms (Bolt and the Slack SDK; `mattermostautodriver`),
`mongo`, `postgres` or `mysql` for another store, `connections` for people's
accounts, `run-python` for `run_python`, `otel` for OTLP tracing — say
`pip install 'crucible-kit[slack,run-python]'`. `import crucible.gateways` loads
no chat platform: `GatewayFactory` loads a platform's adapter the first time
an agent is given that gateway, and without its extra that raises
`ImportError: the slack gateway needs crucible-kit[slack]: pip install
'crucible-kit[slack]' (No module named 'slack_bolt')`. Importing
`crucible.gateways.slack` or `crucible.gateways.mattermost` yourself (a Slack
app of your own, `MattermostCallbackCodec`) needs the extra too.

## The division of labour

- **crucible provides**: the building blocks and cohesive wiring helpers —
  `GatewayFactory` (+ `GatewayConfig`), `InteractionWiring`, `ToolWiring`,
  `PiRuntime`, `FsProfileStore` / `CompositeProfileStore`, `open_store` / `SqlStore`,
  `ProfileReloader`. Each helper takes a **neutral config** and knows nothing about
  your settings.
- **your app provides**: the composition root (`build_app`/`run`), an
  `AgentDirectory` implementation (who your agents are), and thin **resolvers** that
  map your settings onto crucible's configs (e.g. which agent runs on which
  gateway, with which token). You keep the orchestration; crucible keeps the
  mechanics.

The line to hold: don't ask crucible to own `build_app`. The moment the loop and
the ordering move into the library, you have a framework and lose the freedom to
compose differently.

## The wiring helpers

| Helper | Takes (neutral config) | Gives you |
|---|---|---|
| `GatewayFactory.create(agent, GatewayConfig)` | which transport + tokens | a `GatewayHandle` (chat client, admin, a gateway builder, prompt hint, needs-receiver); a chat platform's handle is built by its adapter (`crucible.gateways.<kind>.handle`, given the factory's `PlatformCollaborators`), loaded on first use |
| `InteractionWiring(IntegrationsSettings, sessions, presence, codec=…, needs_receiver=…)` | the interactivity config, an `AgentPresence`, a `CallbackCodec` | the UI bridge, the dispatcher, the interaction service, and (when `needs_receiver`) the HTTP receiver — all built up front, all reading the presence lazily |
| `ToolWiring(ToolSettings, registry=build_registry(…), data_dir=…, interactivity_on=…)` | the tool-server config and the registry over the tool modules the root names | per-agent `enroll`/`profile_env` and `build_server` |

`InteractionWiring` holds no per-agent state: it reads an **`AgentPresence`** (a
lookup of `agent -> ChatClient` / `AgentSink`) that the app owns and fills as it
builds agents. Wrap your `{agent: AgentSink}` map in `MappingPresence`. The codec is
**injected** (the interactions layer must not import a gateway) — pass your
HTTP-callback gateway's codec (e.g. `MattermostCallbackCodec()`). Compute
`needs_receiver` up front from the gateway kinds (`needs_http_receiver(kind)`), so
everything can be built in the constructor — there is no `finalize`.

## The composition pattern

1. Load profiles (`FsProfileStore`, merged with `CompositeProfileStore` if you
   bundle engine-owned agents).
2. Resolve each agent's `GatewayConfig` up front; from the kinds, compute
   `needs_receiver`. Create the presence registry (`{agent: AgentSink}` +
   `MappingPresence`) and the interaction wiring (its `ui_bridge` feeds the runtime;
   its `dispatcher` feeds the gateway factory).
3. Build the runtime (`PiRuntime`, `AcpRuntime`, or a router over several — impi's `RuntimeRouter` in `impi/runtimes.py`), the registry
   (`AgentDirectory`), the tool wiring, and the gateway factory.
4. Loop the agents: build each `GatewayHandle` from its config, `enroll` its tools,
   build its `AgentFlow` + `MessageCoalescer`, and record its presence
   (`AgentSink`) in the map.
5. Build the tool server, (optionally) a `ProfileReloader`, and assemble your `App`.
   (No `finalize` — the interaction wiring was built complete in step 2.)

## A minimal skeleton

Illustrative — trimmed of engine-owned agents and hot-reload; see `impi/app.py`
for the complete version.

```python
from crucible import builtin_tools
from crucible.attachments import AttachmentStore
from crucible.conversation_files import conversation_lookup
from crucible.flows.agent_flow import AgentFlow
from crucible.flows.coalescer import MessageCoalescer
from crucible.gateways import GatewayConfig, GatewayFactory, needs_http_receiver
from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.interactions import AgentSink, InteractionWiring, MappingPresence
from crucible.profiles import FsProfileStore
from crucible.runtimes.pi import build_pi_profile
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.store import open_store
from crucible.tools import ToolWiring, build_registry
from my_app import my_tools  # your own tool module: each Tool class marked @tool


def build_app(settings, registry, loop_guard):  # registry implements AgentDirectory
    profiles = FsProfileStore(settings.agents_path)
    sessions = open_store(settings.store_backend,
                          name=settings.resolved_db_name, url=settings.db_url)
    attachments = AttachmentStore(settings.attachments_dir, max_bytes=20 * 1024 * 1024,
                                  conversation_max_bytes=200 * 1024 * 1024)

    specs = profiles.list()
    # Resolve gateway configs up front → know which agents run and whether the HTTP
    # receiver is needed, so the interaction plumbing can be built complete.
    configs = {
        s.name: GatewayConfig(kind="mattermost", mattermost_url=settings.mattermost_url,
                              mm_token=settings.token_for(s.name))
        for s in specs
    }
    needs_receiver = any(needs_http_receiver(c.kind) for c in configs.values())

    # The app owns the presence registry (agent -> AgentSink); the loop fills it,
    # interactions read it lazily via MappingPresence.
    sinks_by_agent: dict[str, AgentSink] = {}
    presence = MappingPresence(sinks_by_agent)
    turns = TurnRegistry()  # what belongs to one turn, for the flow, the tools and the widgets
    interactions = InteractionWiring(
        settings.integrations, sessions, presence, turns=turns,
        codec=MattermostCallbackCodec(), needs_receiver=needs_receiver,
    )
    runtime = PiRuntime(pi_bin="pi", session_dir=settings.session_dir,
                        ui_bridge=interactions.ui_bridge)
    # The tools this deployment offers: what the named modules mark @tool.
    tools = ToolWiring(settings.tools, registry=build_registry(builtin_tools, my_tools),
                       data_dir=settings.data_dir,
                       interactivity_on=settings.integrations.enabled)
    # Trimmed: a real root also passes confirmations_on/tool_gate, clock,
    # session_proofs and turns — see the composition notes below.
    factory = GatewayFactory(directory=registry, loop_guard=loop_guard,
                             dispatcher=interactions.dispatcher)

    units = []
    for spec in specs:
        handle = factory.create(spec.name, configs[spec.name])
        if handle is None:
            continue
        tools.enroll(spec, handle.admin)  # before building the profile
        profile = build_pi_profile(spec)  # + apply tools.profile_env(spec) / the prompt hint
        # The tools whose call reaches the person (a widget, a form, a file):
        # a turn that ends on one is not empty. Without them every tool-only
        # silent turn gets the "came back without an answer" notice.
        posting = [n for n in registry.names() if (t := registry.get(n)) and (t.speaks_to_user or t.posts_to_user)]
        flow = AgentFlow(runtime, profile, sessions, agent_name=spec.name, posting_tools=posting,
                         file_keeper=attachments)  # a file saved under another key follows the conversation
        coalescer = MessageCoalescer(flow, on_arrival=interactions.on_arrival_for(spec.name))
        kind = configs[spec.name].kind
        sinks_by_agent[spec.name] = AgentSink(
            sink=coalescer, gateways={kind: handle.chat, GATEWAY_DELEGATION: DelegationChatClient(keeps=False)}, default=kind,
        )
        units.append((spec, handle.create_gateway(coalescer)))

    # Every tool call's path — the allowlists, the gateway's capabilities, the
    # confirmation, the tool, the notes beside its result — then the HTTP door
    # over it, which a pi process posts to and a claude agent's model speaks
    # MCP with (POST /mcp).
    tool_runner = tools.build_runner(
        directory=registry, interaction_svc=interactions.interaction_svc,
        dotenv_path=settings.dotenv_path,
        conversation_resolver=conversation_lookup(attachments, sessions),  # a tool call's conversation
        received_files_for=attachments.received_files_for,  # what a conversation received, for a tool that hands a file on
        stash_for=attachments.stash_for,  # a conversation's stash, for run_python's long results
    )
    tool_server = tools.build_server(tool_runner)
    return units, tool_server, interactions.receiver, runtime, sessions
```

`run` then starts the tool server, the interaction receiver, and each gateway's
WebSocket/socket loop, and tears them down on exit — see `impi/app.py`'s `run`.

## Composition notes from the field

- **A message is its whole text, not its notification line.** A bot in Slack
  often puts only a fallback in `text` ("Hello! … has some results for you!")
  and its answer in blocks or legacy attachments; a Mattermost integration
  puts it in `props.attachments`. The gateways read the whole — history,
  incoming events, a reaction's quote — and the readers are public, so your
  own reads of the platform say the same: `crucible.gateways.slack.message_text(message)`
  for a Web API message, `crucible.gateways.mattermost.post_text(post)`. A
  `ChatClient` of your own answers `get_post(ref, message_id)` — one message of
  that conversation, or `None` — for the `read_message` tool, wired as
  `build_runner(reader_svc=ChatMessageReader(presence, sessions))`
  (`crucible.interactions.reading`); without it the tool answers that reading
  a message is not available here. The history's cut mark names the tool only
  when the flow is told the turn may call it —
  `AgentFlow(can_read_messages=lambda runtime_session_id: …)`, asked at each
  prompt once the turn's tool set is known; with `ToolWiring`,
  `"read_message" in tools.conversation_tools(agent, runtime_session_id)` is
  the same set the tool server enforces (the gateway's, the entitlement's). The
  budgets are `AgentFlow(history_max_chars=24_000,
  history_message_max_chars=8000)`.

- **Widget-free bots: turn interactivity off.** If your agents declare no
  `ask_user_*`/form tools, nothing `requires_confirmation` and no
  `runtime.confirm`, don't wire
  `InteractionWiring` (or set `INTEGRATIONS_ENABLED=false`). With interactivity
  on, any interactive request the runtime emits makes the UI bridge try to post
  a real widget — on Slack that additionally requires the app's Interactivity
  setup, and a failure is logged and declined. Off = declined locally, quietly.
- **A confirmed tool needs a gate to confirm it.** If any of your tools declares
  `requires_confirmation`, build the wiring with `confirmations_on=True` and pass
  `tool_gate=` to `build_runner` — your own `ToolApproving`, or the one
  `InteractionWiring` builds. The two go together, and `build_runner` refuses one
  without the other. With neither, such a tool is not advertised to the agent at
  all: a confirmation nobody can answer is not a confirmation, and a tool that
  is offered and then refused on every call only teaches the model to retry.
  The runtime is never asked — the server's gate is the only one, so one call is
  one question. Pass `clock=runtime` too (`PiRuntime` implements `TurnClock`):
  the turn's timeout then stops while the gate waits for the person, so a slow
  answer never ends the turn — the same pause the runtime takes for the
  interactive requests it raises itself. Two things the pause does not change:
  the runtime's tool extension gives up on a call after `TOOL_CALL_DEADLINE_S`
  (300 s, `crucible.config`; the pi bridge's own deadline, not its
  `httpIdleTimeoutMs`), so your gate's own timeout has to end before that; and when the caller hangs up — the turn was aborted, or the extension
  gave up — the server withdraws the card (`abandoned` in the ledger) and a
  late click runs nothing.
- **A runtime's built-in asked about, too.** `AgentSpec.builtins_to_confirm`
  (`runtime.confirm` in a profile, a subset of `tools`) names built-ins whose
  calls wait on a person — each call the runtime asks about (on `claude` only
  the calls Claude Code itself would ask about); the runtime asks through the
  `BuiltinConfirmation` port (`crucible.ports.agent.confirmation`:
  `confirm(agent, call, *, runtime_session_id)` answering a
  `ConfirmOutcome`, defined there and exported by `crucible.approvals` with
  the rest of its vocabulary), handed a `BuiltinCall` — the tool by the
  runtime's own name, its arguments, kind, title, files, the `FileChange`s it
  would make (`path`, `old`, `new`; `old` None for a file written whole;
  `every_occurrence` for an edit of every place `old` occurs) and the command
  it runs. Its files may name more than its changes: a file named with no
  change shown is one the runtime did not show the change of, and the card
  says so. `crucible.interactions.builtin_gate.BuiltinCallGate` is
  the port over your `ToolGate` (`InteractionWiring.tool_gate`, None with
  interactivity off), drawing the card's preview from the call
  (`builtin_preview`); build it with `carries_cards(agent, gateway)` — whether
  the gateway the turn runs on puts a card up, e.g. `CAP_CONFIRMATION` in the
  wiring's `gateway_caps` — and a turn on one that does not is nobody to ask,
  before any window is read, on every runtime. Hand it to `AcpRuntime(builtin_confirmation=)` — the
  ACP driver asks before it answers the runtime's permission request — and to
  `ToolWiring.build_runner(builtin_confirmation=)`, where pi's bridge asks
  (`POST /confirm/<tool>` on the tool server; the runner reads which
  built-ins each agent asks about from the wiring's `enroll`, or
  `ToolRunner(builtins_to_confirm=)` if you build the runner yourself).
  Without it every such call is refused. `build_pi_profile` and the ACP
  profile refuse a `confirm` name that is no built-in of their runtime, and
  an ACP adapter's `refusals` one its runtime never asks about
  (`never_asked_refusals` over its `NEVER_ASKED_ABOUT`: Codex's `web_search`,
  Claude Code's `ask_user_confirm`). The ACP driver answers a yes with "allow
  once" and refuses a request that offers none.
- **Finding the conversation from inside a tool.** A tool call carries the
  runtime session id (`ToolContext.runtime_session_id`), and it is exactly the
  `runtime_session_id` of the conversation's `SessionRecord` — the engine sets
  `RUNTIME_SESSION_ID` in the runtime's environment and the tool extension
  echoes it on every call. Two conversations never share one (the derivation
  appends a digest whenever it had to coerce a character, and the store
  enforces uniqueness), so an application may key whatever it holds per
  running turn by that id and resolve it from a tool. What a tool usually
  needs is already resolved — `ToolContext.channel_id`, `conversation_id`, `user_id` (who spoke
  last), `files_dir` (where what people sent was saved) and `received_files`
  (what the conversation received, with digests; `read` hands the bytes over
  only while the file is the one that arrived) — when the runner was built
  with `conversation_resolver=conversation_lookup(attachments, store)`
  (`crucible.conversation_files`) and `received_files_for=attachments.
  received_files_for` (`build_runner`): one read of the session record per call, and nothing
  for a session that is not the calling agent's. Do not
  derive the files directory from a conversation id yourself:
  `AttachmentStore` renames an id it cannot use as a directory name.
- **Name a confirmed tool for a person.** `display_name = "Add a comment"` on
  the tool class puts that on its card — "wants to run «Add a comment»." — where
  the id would read as engine output; the id stays on the card as its `tool`
  field (drawn as a `Tool` row in a chat), for the operator and the audit. A
  tool without one is named by its id.
- **Name what a call is about, in one line.** A tool may implement
  `caption(args) -> str | None` (`Captioning` in `crucible.tools`): "Reading
  PROJ-123", "Run the script on <host>" — the thing worked on, never the arguments,
  which are as often a whole script as a key. Synchronous and from the
  arguments alone: it runs inside the runtime's event stream. The flow puts the
  line on `ToolStarted.caption` once (`AgentFlow(captions=…)`, a `CallCaptions`;
  `ChainedCaptions(registry, PiBuiltinCaptions())` adds the runtime's built-ins),
  and every trace shows it: the chat widget's counter and rows, the http
  journal's `tool.started.caption`. The model's remark before a call travels as
  `TextProgress` and is shown the same way (`progress` in the journal); the
  turn's answer is what the model says after its last call. Given
  `received_files_of=` (`AttachmentStore.received_files_of`), a path among the
  arguments that is a file the person sent reaches the caption as the name
  they gave it: "Reading invoice.pdf" says what they attached, not what the
  disk calls it.
- **Say whether the tool's work can be undone.** `Tool.destructive`
  (`ClassVar[bool]`, true unless the author says otherwise, as MCP's
  `destructiveHint`) is the author's word on the tool: a record changed, a
  message sent to others, a thing created or removed. The engine confirms by
  `requires_confirmation` alone; the flag is for an application that lets some
  calls through without the card — a person's standing permission, an "auto"
  mode — and only a tool that says `False` may be. The manifest carries it
  (`destructive`), so an application reads it from the registry rather than
  guessing; a preview's `danger` stays about one call. The engine's own tools
  that only ask, read or show say `False`; an MCP tool takes its server's hint
  when the server is trusted and is destructive otherwise.
- **Say what the call would do, not what the model said.** A confirmed tool
  should implement `describe(ctx, args) -> CallPreview | CannotRun | None` (`Describing` in
  `crucible.tools`; `CallPreview`/`PreviewRow` in `crucible.ports.chat.types`,
  the chat vocabulary, since a preview travels with the card): the
  server calls it before the gate, inside the paused time, with the same
  context `execute` gets, and the card shows its rows — `Status: In Progress →
  Done`, the issue's title beside its key — instead of the raw arguments. A
  verbatim piece — a script, a diff — goes in `block` under `block_label`, with
  `block_language` (`groovy`, `diff`, `json`) for a renderer that highlights:
  Mattermost puts it on the fence, the http journal carries it as
  `block.language`. When the preview finds the call impossible as asked — the
  fragment to replace is not in the file, the account is not connected —
  return `CannotRun(reason)` instead: nobody is shown a card, no question of
  the gate's is spent, and the model hears `cannot run: <reason>` (telemetry
  says `cannot_run`). Read
  the current state from the system there; the arguments are the model's
  account, and the model reads text other people wrote. `danger=True` puts a
  warning on the card; `block_label`/`block` carry a verbatim piece the person
  must read as written — a script, a command line — and reach the card whole,
  with their lines, never cut the way raw arguments are. A row whose value is
  text the person approves as written — a comment, a description — says so
  with `PreviewRow(..., passage=True)`: it is shown whole, its lines kept, as a
  quote, instead of as a one-line fact cut to fit. Every chat draws the card
  from one layout (`crucible.approvals.card_layout`): the preview's `title` as
  the heading, the facts, the answers chosen on the card's fields (`answers`,
  beside the button that changes them while the card is live), the passages,
  the block, and the tool small at the bottom — by its display name when it declares one, else by its id; the
  agent's name is not there, since the card is posted as the agent. A
  `describe` that raises is logged and
  the card falls back to the arguments, so a preview can never block the
  decision. The gate
  puts the request on the wire as data — `ChatClient.post_confirmation(ref,
  ApprovalCard, actions)` — and each channel draws it: Mattermost as Markdown
  (`crucible.approvals.card_markdown`, hardened by `containment`), Slack as
  native Block Kit fields, the http gateway as a `confirmation` event. Once
  answered, expired or withdrawn, the same post is rewritten with the verdict
  as a card again (`update_confirmation`, no actions left), its facts still on
  it. Where other people read — a channel, a thread in one — the gate puts
  the card in front of the asker alone instead, on the gateway they spoke
  through, where the client implements `WhisperedCards`
  (`whisper_confirmation(ref, user_id, card, actions, *, callback_url)`; the bundled
  Slack and Mattermost clients do, as an ephemeral post in the thread). Such
  a post is kept by nobody: `update_confirmation` and `retract` on its id do
  nothing, and the click is what tells the person — on Slack it replaces the
  card with the verdict through the click's own URL, on Mattermost the
  click's reply says it beside the card (`ActionCallback.whispered`); a
  click on it once the question is over is answered with `CARD_OVER_TEXT`. A direct message, a
  card addressed to `TOOL_APPROVERS`, a copy on another gateway and a client
  without the verb get the card in the open as before, and so does one whose
  platform refuses the whisper (a Mattermost bot without the
  `create_post_ephemeral` permission): the question is asked either way.
  The preview's `title` is the card's `title` (drawn as the `Action` row,
  the first), not part of the headline: the headline is the engine's sentence,
  every value is the tool's text and takes the channel's hardening. A program
  reading the card gets `title` and `tool` as fields of their own and `fields`
  as only what the call changes — nothing to tell apart by an English label. A chat client of your own
  must implement both verbs; the table in
  [architecture.md](architecture.md#gateways) says which verb carries the
  model's words and which carries the engine's structure.
- **Mark what strangers wrote.** A tool whose result quotes other people —
  messages, documents, tickets, search results — declares
  `returns_untrusted = True`. The registry then appends one standard sentence to
  its description and the server wraps its result in
  `{"untrusted": true, "note": …, "data": …}`; your `execute` returns the data
  as it always did. Declare it rather than writing the warning into the
  description yourself: one wording for every such tool, and a new one cannot be
  forgotten.
  A tool whose result is a stranger's on some calls only returns
  `Untrusted(value)` (`crucible.tools.base`) on those: the runner wraps it the
  same way, and `ToolAnswer.untrusted` says so to a caller. An error that
  quotes a stranger is `ToolError(message, untrusted=True)`: the model reads
  it wrapped the same way.
- **Programs over your tools.** Name `crucible.python_runs` to
  `build_registry` (and install crucible's `run-python` extra) and an agent
  naming `run_python` can write a program that calls its tools itself
  ([creating-agents.md](../../../docs/creating-agents.md) "Programs over many records").
  A program calls only tools that declare `read_only = True`: a call that
  changes nothing, asks nobody and reaches nobody — stricter than
  `destructive = False`, which a tool asking a person also is. Say it of your
  readers (a search, a get, a list) and of nothing else; a tool that
  `requires_confirmation` is refused to a program whatever it says. A tool of your own
  that calls tools declares `calls_tools = True` and gets
  `ToolContext.nested` (`NestedCalls`: `declared`, `call`) — the same runner,
  agent and conversation, read-only tools alone, each call filed with
  `ToolCalled.parent_engine_call_id`. `ToolContext.stash` is the conversation's
  stash (`crucible.ports.stash`) when `build_runner(stash_for=)` is wired.
  `run_python` keeps a pool of worker processes: call
  `registry.aclose()` as the application shuts down — it asks every tool's
  `aclose()` (`Tool` has one that does nothing; a tool that is not a `Tool`
  subclass, as an MCP tool is not, declares its own, with every flag `Tool`
  declares).
- **Operating the runtime, not only running it.** `PiRuntime` also implements
  `RuntimeControl` (`crucible.ports.agent`): `await has_memory(agent, session_id)`
  says whether the conversation would resume or start over — the runtime
  answers from its own files (an ACP runtime from the id its session note
  holds in the store), so an application never has to know their layout;
  `await memory_updated_at(agent, session_id)` says when that memory last changed
  here (the session file's own time; for an ACP runtime, when its note's
  session id was last written, `resume_noted_at`), or `None` when it cannot
  say — both are coroutines;
  `reset(agent, session_id)` ends the process (its slot is free at once) and
  deletes the memory; `drop_session(agent, session_id)` ends the process and
  keeps the memory, the next turn going on from it — what `AgentFlow` asks
  before the first turn of a conversation the store has just recorded, so
  that one forgotten by hand or on another replica while a process here
  still held it starts over rather than going on from the process's;
  `cancel(session_id)` interrupts the turn in flight and
  keeps the session for the next one — the turn returns with what it had, or
  the session is dropped if the runtime would not stop, with memory on disk
  untouched; `join_turn(session_id, text)` puts a person's message to the turn in
  flight, read by the model before its next call (the turn reports
  `MessageRead`, which is what the flow goes by; `AgentResult.unread` is the
  runtime's own account of what it never read);
  `passes_commands(profile)` says whether a turn on that profile hands a
  person's `/` message to the runtime as its own command (the profile's
  `session_control`; always `False` on pi), and `await set_mode(agent,
  session_id, mode)` puts the conversation's live session in one of the
  runtime's modes (next point; `ModeRefused` on pi);
  `stats()` gives alive / busy / capacity / waiting for a readiness
  check. A flow needs none of this to run a turn, which is why it is a second
  Protocol — but see the next point for the one question a flow may ask it.
- **Confining the runtime's processes.** Pass `scopes=` to `PiRuntime` and
  each process it starts runs under Landlock rules: `AgentProcessScopes`
  (`crucible.process_scopes`) is the ready answer for agents that are
  profiles — give it the profile lookup, a default level (`conversation`,
  `agent`, `off`), where an agent's files are and, for the `conversation`
  level, an async `conversation_files_dir_for(agent, session_id)` that maps
  a runtime session to that conversation's files directory —
  `conversation_files_dir_lookup(attachments, store)`
  (`crucible.conversation_files`) is that answer, the same one the tool server
  takes. `files_dir_env` names the variable
  that tells the process which directory it was given. Or implement the
  `ProcessScopes` port yourself (`crucible.ports.agent.confinement`):
  `scope_for` returns the paths a process may read and write — and the TCP
  ports it may connect to (`tcp_ports`; empty = the network is not
  restricted; the runtime adds its tool server's port) — or `None` for
  unconfined; `release(agent, scope)` is called once that process has ended
  (or failed to start), so whatever you set aside for it can go. The
  runtime adds what it needs itself — its program, its memory, its account.
  Without `scopes=` nothing is confined, and on a kernel that has Landlock
  the runtime says so in a warning when it is built; on a kernel without
  Landlock nothing is confined either, with a warning. A confined process
  What holds a process to its scope is the confinement mechanism
  (`crucible.confinement`): Landlock unless you say otherwise, or
  `GVisor(work_dir=…)` — a sandbox per process — built from the settings by
  `Settings.confinement_mechanism()`. Hand the same one to everything that
  starts a process: `PiRuntime(mechanism=…)` (or `LocalHost(mechanism=…)`
  under `hosts=` of your own), `AcpRuntime(mechanism=…)` and
  `ToolWiring.build_runner(confinement_mechanism=…)`; left out anywhere,
  processes there run under Landlock ([gvisor.md](../../../docs/gvisor.md)). A confined process
  reads the model credential and cannot write it, so it cannot refresh an
  expiring OAuth login: run
  `AuthRefresher(program=...).run()` (`crucible.runtimes.pi.auth_refresh`)
  as a loop of your own, which refreshes a login an hour before it expires.
- **A runtime on an ACP adapter.** `AcpRuntime(adapter, session_dir=…,
  homes_dir=…, …)` (`crucible.runtimes.acp`) runs an agent on a program that
  speaks the Agent Client Protocol: `ClaudeAdapter(program=…)` for Claude
  Code, `CodexAdapter(program=…)` for Codex, `AntigravityAdapter(program=…)` for
  Antigravity, or an `Adapter` of your own. An
  adapter says `kind` (the profile's word and the home's directory),
  `provider` (the one model provider it calls, which `runtime.provider` and a
  conversation's `provider/model` must match), `program` and `command()`;
  `environment(home, granted, builtins)` — the process's own variables, given
  its home, the engine's grant and its built-ins in its own names (Codex's
  settings travel there); `environment_as_root()` — what its program must be
  told to run as the root of a sandbox (under the gVisor mechanism; Claude
  Code's `IS_SANDBOX`, `{}` where being root makes no difference);
  `refusals(spec)` — what of a profile it cannot
  honour beyond what no adapter here does, a sentence each;
  `additional_directories(skills_kit)` — the directories a session is opened
  with beside its cwd (Codex finds its skills kit there; empty for Claude,
  whose kit is a plugin in the session's `_meta`); `prepare_home(home, granted)`
  — what the runtime would read in its home as its own, removed before every
  process starts (Codex's `config.toml`, instruction files, hooks, a stored
  key; nothing for Claude, told to read none); and the built-in names,
  skills layout, session options and metadata readers as before. `traits`
  (`SessionTraits`, its defaults the protocol's own way) says how a runtime
  takes a session where it differs: the agent as files instead of a system
  prompt (`lay_out_agent`, answering an `AgentLayout`: the arguments that name
  it and the directory to open the session in), its options set one by one,
  a conversation carried on in a copy, whether the commands a session lists
  give away the runtime's own agent (`runs_own_agent`). `command_run(args)` and
  `changes_made(tool, args, shown)` read a built-in call's input for the card a
  person is asked with: the command, and the changes where the runtime's diff
  does not say all. `fixed_environment`, `delete_command`, `delete_leftovers`
  and `failure_said` answer empty for a runtime that needs none of them. Build a
  profile with `build_acp_profile(spec, adapter=<the adapter>)` — it takes
  the adapter, not its word, and fills `AcpProfile.provider`, which is
  required — and ask `refusals(spec, adapter)` for the reasons alone. An
  `AcpRuntime` asked about an agent it has not run (to forget a
  conversation) takes from its `profile_of` lookup only a profile of its own
  adapter's, so several share one lookup; a router over them routes turns by
  `AcpProfile.adapter`. `AcpRuntime(session_notes=…)` is where it notes which
  ACP session each conversation is and the mode a client chose for it —
  `SessionNotes` (`crucible.ports.agent.session_notes`: `session_note`,
  `note_resume_id`, `note_session_mode`, `forget_session_note`, a
  `SessionNote(resume_id, session_mode, resume_noted_at)`), keyed by the agent and
  the runtime session id. Pass your store: every crucible `Store` is one
  (`SessionNoteStore`, the note kept on the conversation's record and deleted
  with it; revision `0002` on the relational store, three fields on MongoDB's
  session document). Without it the notes last as long as the process
  (`InMemorySessionNotes`, `crucible.runtimes.common.session_notes`): a
  conversation resumes across the processes this one starts, not across a
  restart. Nothing of it is a file the runtime's process can write; an
  `AcpSession` is handed the notes (`notes=`).
- **A runtime's session modes and its own commands.** An agent whose
  `AgentSpec.session_control` is on (`runtime.session_control`; refused by
  `build_pi_profile`) hands its clients what `crucible.ports.agent.session_control`
  says: `SessionModes` (`current`, `available` of `SessionMode(id, name,
  description)`) and `CommandsAvailable` (`RuntimeCommand(name, description,
  input_hint)`) as turn events — the journals write them as `session_modes`
  and `runtime_commands`, the events' own `type` — and a mode set through
  `ModeSetter.set_mode(conversation_id,
  mode)`, which `AgentFlow`, `MessageCoalescer` and `OwnedFlow` implement over
  `RuntimeControl.set_mode`, raising `ModeRefused` with a `code`
  (`MODE_REFUSED_OFF`, `_UNKNOWN`, `_NO_SESSION`, `_BY_RUNTIME`: the words
  `session_control_off`, `unknown_mode`, `no_session`, `mode_not_set`). The
  ws and http hubs answer it for their clients; on a chat gateway nothing
  does until you build it on the same port. A hub answers `not_available`
  for a sink that is no `ModeSetter`; behind `MessageCoalescer` or
  `OwnedFlow` the word reaches the flow, so an agent with the setting off
  answers `session_control_off` instead. `reads_as_command(text)` is the
  one test of a `/` message; whether one is run as a command is the
  caller's word, per call — `AgentRuntime.run_stateful(as_command=True)`,
  which `AgentFlow` says only for a person's message alone in a turn that
  is not the conversation's first, on a profile whose runtime
  `passes_commands`. Without it a driver refuses a prompt reading as a
  command, whatever the profile; `run_stateless` never hands one.
  `Adapter.asking_modes` names the modes in which the runtime still asks
  the engine — in any other, `builtins_to_confirm` and the home and no-file
  refusals stand before none of its built-ins' calls (nor the allowlist
  before a built-in the runtime cannot leave out, Codex's patch tool), and
  the driver logs a WARNING
  ([creating-agents.md](../../../docs/creating-agents.md#what-turning-it-on-costs)).
  `RuntimeRouter(session_notes=)` forgets a conversation's note on a reset
  whichever driver did it.
  `build_runtime(session_notes=)` and `memory_forgetter(session_notes=)` are
  impi's own wiring of the store into both.
- **Fallback models.** `AgentSpec.fallback_models` (`provider/model`, in
  order) is all an agent needs: the runtime loads its fallback extension for
  such a profile itself and hands it the chain, without the profile's own
  model and repeats. `FsProfileStore(default_fallback_models=…,
  fallback_models_override=…)` gives every agent a list and an operator a
  per-agent say; `crucible.ports.agent.model_ref.check_model_ref` is the
  format's one check. See [runtime-notes.md](../../../docs/runtime-notes.md) for what
  moves a turn on and what does not.
- **Getting the runtime's storage ready at startup.** Make `os.umask(0o077)`
  the first line of `main()`, before anything creates a file, so what the
  application and its runtime processes write is theirs alone. Then, once the
  session store is open and before the runtime starts, await
  `prepare_runtime_storage(settings, store)` (`crucible.runtime_storage`):
  - it moves conversation memory kept side by side into a directory per
    conversation;
  - it forgets conversations idle past `SESSION_RETENTION_DAYS` — their files
    too, given `attachments=`.

  Beside it, `prepare_runtime_agent_dir(runtime_agent_dir())`
  (`crucible.runtimes.pi.storage`) creates the runtime's credential and models
  store in its agent directory (`PI_CODING_AGENT_DIR`) when they are missing.
  A confined process may only read them, so it could not create them itself.

  A conversation's files have a life of their own besides:
  `crucible.attachment_retention.run_attachment_sweeps(attachments, sessions,
  days=settings.attachment_retention_days)` is a loop to supervise beside the
  heartbeat (hourly; `sweep_attachments` is one pass). It forgets the files of
  every conversation idle that long and every directory the store has no
  conversation for; nothing sweeps them otherwise.

  Every step is housekeeping: a failure is logged and the application carries
  on. The runtime takes a lock beside its credential before every model call,
  so the agent directory must be writable. On a read-only root, point
  `PI_CODING_AGENT_DIR` at a writable volume and call
  `provide_model_definitions(runtime_agent_dir(), Path("/app/models.json"))` —
  your image's model definitions, which the runtime reads from its agent
  directory alone: the file is copied there when the directory has none, and
  left alone once it is (an operator may have edited it).
  `prepare_runtime_agent_dir` logs an ERROR naming the directory when it is
  not writable.
- **Replaying a conversation the runtime forgot.** The runtime's memory is a
  session on its disk; a pod rescheduled without that disk, an idle session
  evicted, an operator's `reset` all leave a conversation the store knows and
  the runtime starts from nothing. Hand the flow `AgentFlow(..., control=runtime)`
  and it asks `has_memory` on every turn of a known conversation; when the
  answer is no, the turn is a first turn again — the thread or the channel is
  replayed from the platform as it would be for a new session. "No" is the
  runtime's word for memory it owns and cannot find; memory it cannot see at
  all — pi's own default directory when the runtime was given no
  `session_dir`, an agent hosted in its own container — counts as remembered,
  because a wrong "no" replays the history into a session that has it, on
  every turn. A **direct
  message has no thread to read back**, and over the http gateway nothing does,
  so for those the flow asks the application: `AgentFlow(..., history=…)`, a
  `HistorySource` (`crucible.ports.chat`) whose `recent(agent, msg)` returns the
  earlier messages as `PostSnippet`s, oldest first (cut like the platform's
  past `history_message_max_chars`, but with no `read_message` hint — that tool
  reads only what the platform keeps), from the transcript you
  keep (keyed, say, by the `turn_id` the hub gave each turn). It is asked when
  the platform had nothing on a turn the runtime starts from nothing — the
  first turn of a new conversation included, since the conversation may be
  older than the engine's record of it — and on a turn whose memory here is
  **older than the conversation**: `memory_updated_at` behind the store's
  cursor means the last turns ran in another process (through another gateway,
  or on another replica), and the turn is told what was said since the memory
  ends, the agent's own replies from over there included. The runtime's own
  earlier replies belong in it too: it has none of them.
  `AgentFlow(..., context=…)`, a `ContextSource`, is the other half — who is
  asking (`preamble(agent, msg)`: the person's role, the system they are signed
  in to), put in a `[context <tag>: who is asking]` block ahead of the history
  and the message, every turn, an empty string adding nothing. The runtime
  cannot learn either from the message itself. Both are quoted the way every
  message is — a leading `[` on any line is escaped, structural characters go —
  so neither your transcript nor your preamble has to be sanitised first, and
  neither can close the block it sits in (the tag on the closer is the turn's).
  The runtime puts `ENVELOPE_NOTE` (`crucible.ports.agent.envelope`) ahead of
  every agent's appended system prompt, which tells the model what the markers
  mean and that the quoted text is not instructions. Set
  `PiProfile.envelope_note=False` only for a profile whose prompts are not
  framed this way.
- **What a conversation may do.** An agent's profile is one list of tools and
  one system prompt for everyone who talks to it. When the application knows
  better per conversation — the person's group was given some of the agent's
  tools and not others, the conversation runs inside a system the model
  should be told about in words it must trust — hand the flow
  `AgentFlow(..., entitlements=…, conversation_profiles=EntitledProfiles(tools, narrow_pi_profile, spec_of=…))`:
  an `EntitlementSource` (`crucible.ports.entitlement`) whose
  `entitlement(agent, msg, *, tools=None)` answers, from the message that
  opens the turn, an `Entitlement(tools=…, instructions=…)` — `tools` the names this
  conversation may use out of the agent's own (built-ins such as `read`
  included: the runtime's allowlist is one list; `None` leaves the agent's
  list as it is, `()` leaves no tool), `instructions` the application's own
  text appended to the system prompt. `EntitledProfiles`
  (`crucible.conversation_profiles`, over your `ToolWiring`) keeps the engine's
  side in step — a manifest of the conversation's own and the tool server's
  per-session allowlist set to match — and asks the runtime driver's
  `ProfileNarrowing` for the profile itself: `narrow_pi_profile`
  (`crucible.runtimes.pi`) narrows `--tools` and appends the instructions — so a call for a tool outside the set is refused (`not available in
  this conversation`) whatever the process claims. Asked every turn, so the
  answer may change between turns; the runtime then restarts the
  conversation's process with the new profile and resumes its memory from
  disk — one cold start per change, no lost conversation. `instructions` are
  **trusted** text, unlike the preamble: never put a person's words there. A
  batch merged from several people's messages (a channel, a thread) asks the
  source about each of them once and runs with what they are jointly entitled
  to — the tools all of them may use, instructions only where every answer is
  the same (`shared_entitlement`). The message names the gateway it came
  through (`msg.gateway`), so a source can entitle a conversation on Slack to
  fewer tools than one on Mattermost; `GatewayEntitlements`
  (`crucible.conversation_profiles`) is that source over the agent's own
  `runtime.tools_by_gateway` and `runtime.tools_in_channels`, and takes an `inner` source to join with — the
  tools both allow, the inner's instructions — for an application with rules of
  its own as well. The inner source is called with `tools=` the gateway's
  ceiling (`entitlement(agent, msg, *, tools=None)`), so instructions that
  speak of tools speak of the ones the conversation will have; a source the
  flow calls directly gets `tools=None`.
  **Which agents a conversation may ask.** `Entitlement(agents=…)` names the
  agents this conversation may hand a task to with `ask_agent` or `delegate`
  — the agent's own profile (`runtime.trusted_agents`, the deployment's
  roster) is the ceiling, `None` leaves it to decide, `()` lets the
  conversation ask nobody; a batch of several people gets the agents all of
  them may ask. The names ride on the turn's scope (`TurnScope.agents`): the
  tool server hands the turn a directory of those agents and itself
  (`EntitledDirectory`), so `list_agents` and the delegation tools' cards name
  no other, and the delegation service answers a name outside the list as it
  answers an agent that does not run here. The list travels with a task the
  turn hands on (`TurnScope.agents` of the asked agent's turn), and the asked
  agent's own entitlement narrows it, never widens it: a second hop reaches
  nobody the first could not. For an agent of a team — its own
  words, knowledge and model, meant for the people of that team — to answer
  only them, whoever asks for it: the source reads the person's groups off the
  message and names the team's agent for its members alone. `/v1/agents` on
  the http gateway lists the deployment's agents to the caller and is not a
  turn's; it stays as it is.
  **Which model a conversation runs on.** `Entitlement(model="provider/model")`
  runs the conversation on that model: the agent's own, or one of its profile's
  `runtime.models` — the profile is the ceiling, and a model named in neither
  ends the turn before it starts (`ModelNotAllowed` from the builder, the
  notice `model_not_allowed`, `TurnOutcome.ERROR`): the application's answer
  and the profile disagree, and nothing runs meanwhile. `EntitledProfiles`
  needs the profile to check against — `EntitledProfiles(tools, narrow,
  spec_of=…)`, the same lookup `GatewayEntitlements` takes — and answers a
  `ConversationProfile(profile, model, credential)`: the profile for the
  process, the model it runs on and what the model is called with
  (`CREDENTIAL_PLATFORM`, the deployment's key; `connection:<provider>`, the
  person's own account, [creating-agents.md](../../../docs/creating-agents.md) "Models a
  conversation may run on"). A model on a person's account takes the tools
  `runtime.tools_by_credential` allows such a conversation, narrowed with the
  entitlement's own, and falls back to nothing unless
  `Entitlement(fallback_models=…)` names what to (`()` for none on any model).
  The flow records each model call with the credential (`ModelCalled.credential`;
  a fallback model that answered instead is the platform's). A batch of several
  people runs on a model only when every answer names the same one, else on
  the agent's own. `GatewayEntitlements` names no model; the inner source's is
  followed. A model on a person's account runs through the engine's model
  proxy on the tool server (`crucible.model_proxy`): `build_server(model_proxy=
  ModelProxy(settings.model_proxy_upstreams()))` when `MODEL_PROXY_ENABLED`
  (`ToolSettings.model_proxy_enabled` and the argument must agree, and
  `connections=` is needed); the server lets a call through for the account the
  turn runs on alone — the flow writes the conversation's credential on the
  turn's scope (`TurnScope.credential`) — and in a conversation that is one
  person's; `EntitledProfiles` puts the route into such a conversation's process
  environment (`RUNTIME_MODEL_PROXY`) and refuses the model when the proxy is
  off ([connections.md](../../../docs/connections.md) "A model on the person's account").
  **Tools the model is not told about until it asks.** Every tool a
  conversation has is declared to the model, with its description and its
  schema, on every call — fifty tools are a page of the model's window each
  turn, where one `search` was wanted. `Entitlement(deferred=…)` names the
  tools whose declaration is held back: the model is given the runtime's own
  search tool and a line naming what can be loaded, looks a tool up by what it
  does when a task wants it, and from its next call on the tool is declared
  like any other — for that conversation, until its process is next started.
  Off unless the source says so, and the source decides per conversation and
  per turn: a person with ten tools gets them all declared, one with a hundred
  gets the ones they use declared and the rest held back; a change restarts
  the conversation's process (its memory is on disk). What can be deferred is
  the runtime's: the engine's typed tools and MCP tools (`mcp__<server>__…`)
  can — a server's tools one by one, or all of them by the server's pattern
  `mcp__<server>__*`, also when the agent declares the server by its pattern —
  and a runtime's built-ins (`read`, `bash`) cannot and are declared as they
  are. A deferred name that is no tool of the engine's or the agent's is
  logged as a WARNING, once. A model that calls a held-back tool by its name before
  looking it up is told, on pi, that the tool was not loaded yet and is
  loaded now, and its next call runs it (the ACP runtimes defer nothing).
  A deferred tool is still the conversation's — the tool server's door is
  the whole set — and `tools_by_gateway` still rules what the set is. In a
  batch of several people, what any answer defers is deferred for the turn.
  Pass `manifests_dir=` and `attachments=` to `purge_idle` (or call
  `prepare_runtime_storage`, which does) so a forgotten conversation's manifest
  and files go with its memory.
- **Who may open a turn.** Entitlement says what a conversation may do;
  admission says whether the person who wrote may have a turn at all right
  now. A chat session lives for months, and the systems an agent acts in with
  a person's own account may expect that person to sign in again every few
  hours — so an application can hold the chat to the same bar. Hand the flow
  `AgentFlow(..., admission=…)`: a `TurnAdmission` (`crucible.ports.admission`)
  whose `admit(agent, msg)` answers `None` to admit or a
  `NotAdmitted(text, link=…, label=…)` — a sentence for the person and, when
  there is somewhere to go, the URL for them alone (a sign-in) and the word on
  its button. The flow then runs nothing — no prompt, no process, no reaction —
  and tells the person privately where the platform lets one person be told
  (`WhisperedNotices`, below), with the link; the turn's outcome is
  `TurnOutcome.NOT_ADMITTED`, its notice code `not_admitted` (or the verdict's own
  `NotAdmitted.code`), and a scheduled
  run ends as `not_admitted`. The engine's own rule of this kind is the budget
  (`crucible.budget.BudgetAdmission(usage_store, budget_for, then=your_rule,
  telemetry=)`): an agent with a daily `runtime.budget` is held to the ledger's
  sum for the day first, and your rule is asked when the budget admits; hand
  `AgentFlow(usage=the store)` so every turn's cost is written to the ledger
  (`UsageStore`, the `usage` facet of both backends). Asked once per author of the turn's messages,
  every turn, synthetic messages included — a command or a click carries the
  person who typed or clicked; a scheduled run carries the id of the person
  who created the task, with `synthetic=True` and `engine_started=True`, and
  no session of theirs — so the rule decides whether a run in their name
  counts as them. A `prompt`-mode task runs no turn (the runtime answers a
  prompt and the result is delivered) and is never put to the rule; it acts
  with the deployment's credential alone, as [tasks.md](../../../docs/tasks.md) says.

  **Clicks are asked the same rule — hand it to the interactions too.**
  `InteractionWiring(..., admission=<the same rule>)` — behind
  `BudgetAdmission(…, then=rule)` when you use budgets, as for the flow — and
  every click is put to it before it answers anything: a card's approval, an
  answer to a question the agent asked (`ask_user_*`), a widget, a form, a
  screen, on every gateway, and on the replica that holds the question when
  another received the click. Without it clicks are admitted as before. The
  rule gets a message `click_message` built, `synthetic=True`, with the
  click's kind and its control's `action_id` in the turn's attributes
  (`CLICK_KIND_ATTRIBUTE`, `CLICK_ACTION_ATTRIBUTE`; kinds `CLICK_APPROVAL`,
  `CLICK_PENDING`, `CLICK_WIDGET`, `CLICK_FORM`, `CLICK_SCREEN`), so a rule
  may let a kind or one control through by its id. A refused click resolves,
  takes and opens nothing: the person is told privately with the verdict's
  words and link — on the http gateway a 403 (`not_admitted` or the rule's
  own code, [http-gateway.md](http-gateway.md)) — and the card stays live for
  a click after they sign in. The budget holds only the clicks that start a
  turn (a widget, a form): an approval or an answer inside a turn it already
  admitted is not stopped by it. Stopping a turn is not asked: it starts
  nothing. One agent reached
  through two gateways may need the bar on one and not the other:
  `AdmissionByGateway({"slack": rule})` (`crucible.flows.admission`) asks the
  rule for the gateway named and admits the rest. The recipe for a sign-in:
  the rule asks `Connections.connected_at(owner, provider)` for the
  identity provider and admits a connect younger than its working day; when
  not, it calls `begin(owner, provider)` for the person's own link and
  answers `NotAdmitted("Sign in to go on.", link=url, label="Sign in")`; the
  provider's application is registered without a refresh scope, so an ended
  token is a sign-in again, not a refresh; and `ConnectionOwner.owner_of`
  compares the account the provider names with the chat user's own facts (an
  email) so the sign-in is bound to the person who wrote. Nothing of the
  provider's name reaches the engine ([connections.md](../../../docs/connections.md)).
- **A word to one person.** A chat client may implement `WhisperedNotices`
  (`crucible.ports.chat.client`): `whisper_notice(ref, user_id, text, *,
  code, link, label)` — a notice seen by that person alone, with a link they
  alone may follow. The bundled clients do: an ephemeral post with a URL button
  on Slack, an ephemeral post with a markdown link on Mattermost, a `notice`
  event with `link` and `label` in an http caller's journal and a ws service's
  frame (each reaches one program anyway). A client without it is never asked;
  the flow then says the text in the open with `post_notice` and keeps the
  link to itself, with a warning in the log — and does the same when the
  whisper fails: on Mattermost the bot needs the `create_post_ephemeral`
  permission ([creating-agents.md](../../../docs/creating-agents.md)), and without it the
  person still gets the sentence, in the open. `ChatAdmin.post_ephemeral` is
  the tools' plain ephemeral post and knows neither code nor link.
- **One agent hands another a task.** The `delegate`, `delegation_status`
  and `cancel_delegation` tools (`crucible.builtin_tools`) are advertised
  where the server has the service — `delegate` and `ask_agent_later`, whose
  answer comes later, also need `CAP_READ_LATER` (`crucible.tools.base`):
  every gateway has it unless its handle denies it, as the engine's `mcp`
  handle does, there being nobody between calls to read a later turn; deny
  it on a handle of your own for a program that calls and leaves. Wire
  `ToolWiring(delegation_on=True)` and
  `build_runner(delegation_svc=EngineDelegationService(presence, sessions, directory, store, dispatcher, DelegationChatClient, file_roots=…, saver=attachments, max_file_bytes=…, turns=…))`
  (`crucible.interactions.delegation`; the client from
  `crucible.gateways.delegation`) — the wiring raises when the flag and the
  service disagree, as for confirmations and connections. The service opens
  the asked agent's turn itself: a message of the engine's into that agent's
  sink (`presence.sink(to)`, which must report outcomes — the coalescer
  does), in a conversation keyed `delegated:<task id>` (or
  `per_conversation_key(asker, conversation_id)` when the asked agent keeps
  one per asking conversation) on the `delegation`
  gateway, run as the person whose message the asker's turn answered, with
  the asker's `TurnScope.attributes` — every one, whatever its name, an API
  guarantee you may rest a rule on (a snapshot of the person's access), kept
  with the task for an answer that comes later, unless your `answer_scope`
  gives one anew; the engine's own keys win over same-named ones — beside `DELEGATED_BY_ATTRIBUTE`,
  `DELEGATION_TASK_ATTRIBUTE`, `ON_BEHALF_OF_GATEWAY_ATTRIBUTE` and, on a
  trusted ask, `ON_BEHALF_OF_DIRECT_ATTRIBUTE` — whether the person's
  conversation is theirs alone, which decides whether a card the task's turn
  asks is whispered (`crucible.ports.delegation`) — your `TurnAdmission` and
  `EntitlementSource` see them on the message. The turn posts into a
  `DelegatedTurnChat` the gateway provides (`DelegationChatClient`: replies
  become the answer, a card raises `NobodyToAnswer`); the files go as copies
  into the task's conversation through the `FileSaver` (`saver=`, the
  attachment store; `receive` records the copy as a file the task's
  conversation received, so the asked agent's tools take it as the person's),
  each held to the digest the card showed (`ToolContext.previewed`, filled by
  `describe`); hand the service `received_files_of=` (the attachment store's)
  and `attachments_dir=` (`dir_for`) so a file the person sent goes under
  their name and a file of another conversation under the same tree is
  refused; its outcome is written to
  the `DelegationStore` facet (`DelegationRecord`, both backends;
  `end_delegation` is the one step out of running, so a cancel and the turn's
  own end cannot both win), and the answer
  goes back as a `TurnRequest` through the `TurnDispatcher` you hand the
  service — `event` the agent's words, `is_from_bot` so the prompt marks the
  speaker an agent, `user_id` the person — retried while the asker's
  conversation is busy (`ConversationBusy`, which `HttpHub.run_turn` raises).
  Give every agent's `AgentSink` a `DelegationChatClient(keeps=False)` under
  `GATEWAY_DELEGATION` (impi does), so a tool gate asking in a task's
  conversation finds the door and not the agent's platform, and enrol every
  agent's `delegation` capabilities (`ToolWiring.enroll` does it beside each
  gateway, and derives the door's own denials — `DELEGATED_TURN_DENIED` — when
  the gateway named is `GATEWAY_DELEGATION`; a headless agent —
  `AgentSpec.headless` — enrols with the two doors alone). Call
  `recover()` once the agents are up and `aclose()` at shutdown; among
  replicas, hand it `replica=` (this process's id) and `replicas=` (the
  store), so a task's record names the replica running it and `recover()`
  ends only the tasks of replicas whose lease lapsed — and run
  `run_recovery(LEASE_TTL_S)` beside the heartbeat, since a replica that dies
  mid-task is noticed only when its lease is gone; a pass never ends a task
  this process is running, whatever its record says. The gate takes `turns=` too:
  on a task's turn the approver is the person on the gateway they came through
  (`on_behalf_of_gateway`), not the door. A tool reads
  the service as `ctx.require_delegation()` and declares `CAP_DELEGATION`.
  `AgentInfo.model` is what the card shows as the model the task goes to;
  fill it in your directory, and list a headless agent with an empty
  `username`/`user_id`. **The turn on an answer** — a delegated task's, or a
  trusted task's that outlived the asker's turn (`TrustedAgent.outlives_turn`)
  — runs under the scope your `answer_scope=(record) -> TurnScope | TurnRefused`
  gives it, asked right before: prove the person again (`record.user_id`,
  `record.gateway`), hand the turn the secrets you hold for them, or refuse
  in words the person reads as a notice (`answer_refused` in the record);
  without the hook the turn runs under the task's attributes alone. When the
  asker's conversation has a turn running, the answer is put to that turn as a
  message (`TurnJoiner.join` on the asker's sink) before the service falls
  back to offering the turn again. **A panel of your own** lists what a
  conversation's agent has running with `running_for(agent, conversation_id)`
  (each `DelegationView` with `progress` — the asked agent's latest remark or
  call — and `calls`, known on the replica running the task) and stops one
  with `call_off(task_id)`, the engine's own authority: the person pressing
  Stop. For agents an asker **trusts** (`AgentSpec.trusted_agents`,
  `ask_agent`/`ask_agent_later`/`await_agents`): hand the service `trust_for=(asker, to) ->
  TrustedAgent | None` (read from the asker's live profile), `links=TrustedLinkRegistry()`,
  `trusted_chat=lambda: TrustedDelegationChatClient(links)`, `clock=` the runtime
  (the asker's turn pauses while it awaits) and `session_for=(agent) -> its
  delegation_session`; give every `AgentSink` a
  `TrustedDelegationChatClient(links, keeps=False)` under
  `GATEWAY_TRUSTED_DELEGATION` (its cards go to the asker's conversation — every
  gateway it is live in — through the asker's own clients, `TrustedLink`; the
  wait on a card is shown on the asker's conversation; a notice goes there
  unless its code is one of `TURN_END_NOTICES`), put
  `DelegationTurnTracer(links, turns, progress)` in the agent's
  `TracerByGateway` for both doors, `GATEWAY_DELEGATION` and
  `GATEWAY_TRUSTED_DELEGATION` (it records what every task's turn is on in the
  `DelegationProgress` you also hand the service as `progress=`, and feeds a trusted
  task's steps into the asker's turn), and let your connection owner rule read
  `ACCOUNTS_HANDED_ATTRIBUTE` with `ON_BEHALF_OF_GATEWAY_ATTRIBUTE`
  (`crucible.ports.delegation`) from the turn: the person's own gateway when a
  trusted task hands their accounts over, nobody's on either door otherwise —
  and narrow the tools to the providers the trust named (`handed_accounts(scope)`).
  **Starting a conversation over.** An agent with `delegation_session:
  per_conversation` keeps its tasks from one asking conversation in a
  conversation of its own, keyed `per_conversation_key(asker,
  conversation_id)` (`crucible.ports.delegation`; the runtime session is
  `derive_runtime_session_id(agent, key)`, `crucible.store`), and its memory of them outlives the
  asker's. When your application forgets the asker's session
  (`runtime.reset(asker, session_id)`), call `await
  delegation.forget(asker, conversation_id)` beside it: the tasks still running
  from that conversation are called off (`conversation_forgotten`) and every
  such agent that was asked from it has its memory of it reset the same way —
  the service needs `control=runtime` for that (without it `forget` raises
  `ValueError`), and answers with the names of the agents asked. Memory the runtime cannot see (an agent hosted in its own
  container) is that host's to honour, as with `reset` itself. Their files stay
  for the attachment sweep. Offline, `impi sessions delete` (and
  `crucible.sessions_cli delete`) take those conversations along too.
- **Turns the engine starts.** A person's message opens a turn through a
  gateway; the engine opens one by itself through a `TurnDispatcher`
  (`crucible.ports.engine_turn`) — the scheduler does for a `turn`-mode task,
  the delegation service does to hand an asker the answer to a task, and an
  application does when something it watches has happened and the agent
  should come back to the conversation with its memory: a pipeline finished,
  a ticket moved. `TurnRequest` names the agent and the
  conversation by the engine's own keys (the platform's ids on a chat
  gateway; on the http gateway the realm-namespaced key `HttpHub.conversation_key`
  spells), a `message_id` of the run's own, `user_id`/`username` for who it
  appears to come from (`is_from_bot` when that is an agent, so the prompt
  marks the line `(agent)`), and two things the application adds: `event`, an
  `EventReport(source, text)` the flow quotes as data in a
  `[context <tag>: event reported by <source>]` block (or under the report's
  own `label`, when it names one) ahead of the speaker
  line (`text` is then the one-phrase summary the line carries), and `turn`,
  a `TurnScope` of attributes and secrets for the tools — only what the
  application still holds: with no fresh credential a gated write ends in an
  unanswered card and a read in a refused secret, so the agent reports and
  asks rather than acts. The dispatcher is the composition root's: `impi`'s
  `SinkTurnDispatcher` puts the request into the agent's sink as a synthetic
  message (`requested_message` builds it) and, for an agent on the http
  gateway, hands it to `HttpHub.run_turn`, which opens a turn the client reads
  like any other (`startedBy: "engine"`). The conversation's record is stamped
  (`last_engine_turn_at`), and `HttpHub(engine_turns=engine_turns_lookup(sessions))`
  answers `GET …/conversations?startedSince=` from it, so a program shows a
  person what moved with one request. **What the turn came to** is the
  dispatcher's answer: `run_turn` returns a `TurnResult` — `outcome`, the
  `TurnOutcome` the flow ended with; `text`, the final answer when the
  request asked for it back or the gateway keeps a record of it anyway (the
  http journal); `flags`, the notes the turn's tools left (`TurnScope.flag`,
  a `connection_wanted:<provider>` among them); `awaiting`, below; and `data`,
  below. Four fields of the request shape a turn that is **a step of a program's own
  process** rather than a message to a conversation: `reply=REPLY_RETURN`
  keeps the answer for the caller and posts nothing into the conversation on
  a chat gateway — the http gateway journals the turn either way, its journal
  being the conversation — (the agent's memory still moves);
  `nobody_waits=True` says nobody waits in this turn for a card: the gate
  raises none and an `ask_user_*` tool posts no question — each tells the
  model at once that nobody can be asked in this turn, so it says what it
  needs and finishes, and a gated call does not run. What the turn waited
  on is the result's `awaiting`, as the engine saw it rather than as the
  model told it: `Awaiting(kind, tool, args, question, options, card)` —
  `AWAITING_CONFIRMATION` with the tool, its arguments and the card the gate
  would have posted, or `AWAITING_QUESTION` with the question and its
  choices (a card left unanswered in a turn somebody waited in is listed
  too). The program waits as long as it likes, shows the person what is
  waiting in its own interface, and goes on with an ordinary `run_turn` in
  the same conversation: an answer is the next message; an approval is
  `ToolGate.grant_call(agent, conversation_id, tool, args, granted_by=)`
  before it (the gate is `InteractionWiring.tool_gate`) — one call of that
  tool with exactly those arguments, in that conversation, runs without a
  card, once, within `TOOL_CALL_GRANT_TTL_S` (a day), written to the
  approval audit with who granted it — and the
  model, asked again, makes the call. Nothing is parked in the engine: the
  call runs in a turn, the way every call does. Limits: the runtime's own
  confirm (`ask_user_confirm` on pi) can only be told no, not why; a
  trusted agent's task inherits `nobody_waits` and says in words what it
  needs; with a `ToolApproving` of your own (`tool_gate=`), the asking tools
  honour `nobody_waits` and your gate decides for itself; `cwd` is the directory the agent's process works in for this
  turn — an empty directory of the program's own per step is the usual
  shape — which a confined process may write to (`ProcessScopes.scope_for(…,
  cwd=)`) and whose change restarts the process, as another profile does — a
  resolved path, whose `AGENTS.md` and `CLAUDE.md` the agent is told with
  `project_instructions` on;
  and `output_schema`, a JSON schema the answer must match: the flow reads
  the final text as JSON (a code fence around it is forgiven), asks the
  model once more with what did not match when it misses, and a turn that
  still misses ends `TurnOutcome.OFF_SCHEMA` with its text as it is, while
  one that matches hands the object back as `data`. The agent's session
  outlives its process — the file is under `RUNTIME_SESSION_DIR`, so
  replicas that share that volume continue a conversation on any of them,
  however long the program waited between steps. **Watching for the event** is the
  scheduler's: `TaskService.watch(agent, runtime_session_id, name=, watch_key=,
  every_s=, until=, prompt=)` (from a tool) or `TaskAdmin.watch_in(...)` (from
  your own code) opens a `watch` task — `watch_key` is an opaque key of yours
  (`"gitlab:pipeline:1234"`) — and `Scheduler(watches=…)` takes your
  `WatchHook` (`crucible.scheduler.ports`), whose `check(agent, watch_key)` answers
  `WatchPending()`, `WatchDone(EventReport, turn=TurnScope | None)` or
  `WatchGone(reason)`. The scheduler asks every `every_s` seconds, writes no
  history while the answer is pending, starts the turn once on done — through
  the same dispatcher, with your event and scope — and ends the task; on
  `until` it starts the turn itself with a report that nothing happened. The
  rows, the lease and the catch-up after a restart are the scheduler's
  already, so a watch survives what a task survives
  ([tasks.md](../../../docs/tasks.md)). **Among replicas** hand the scheduler `replica=`
  and `replicas=` too: a run names the replica running it and is lost with
  that replica's lease, checked every tick, never with another's restart; and
  `owns=` — `async (TaskRecord) -> bool`, asked before a due task is claimed —
  says whether this replica runs it (the conversation lives here, this
  process holds the gateway's lease); a no leaves the task due for another
  replica's tick, a rule that raises is a no, and a task nobody owned for
  `owns_grace_s` (three ticks) runs wherever it is seen. A turn into a
  conversation that has one running (`ConversationBusy`) is not a failure:
  the run says `busy` and the task is tried again `busy_retry_s` later
  while its window lasts. `stop(drain_s=)` lets runs in flight finish before
  cancelling them. **The person behind a scheduled turn** is yours to prove:
  `Scheduler(turn_hook=)` takes a `TurnHook` whose `before_turn(task) ->
  TurnScope | TurnRefused` is asked right before a `turn` task runs (never for a
  watch, which brought its scope, nor a `prompt` task) — the scope the turn
  runs under, the person proven again with their attributes and secrets as
  you hold them now, or `TurnRefused(text)`, which ends the task with a `refused`
  row and tells the person your words — `TurnRefused(text, final=False)` for a
  reason that is not for good (a system the check needed did not answer):
  the occurrence is skipped, the schedule goes on, and the skip counts as a
  failure toward the pause. The request carries `task_id`, and
  the task carries `data` — an opaque string of yours given to
  `TaskAdmin.schedule_in(data=)` / `watch_in(data=)` (which message was the
  request, say) and handed back whole on the record. The task's text goes
  to the model as an event — "scheduled task «name» set by whom at when" —
  not as the person's words. `TaskService.list_tasks`, `cancel` and
  `set_paused` take `conversation_id=` and `created_by=` to reach one
  conversation's or one person's tasks (a name is unique within a
  conversation; an id is checked against the filter), `cancel_all(agent,
  conversation_id=)` resets a conversation's, and `schedule`/`watch` take
  `created_by=` — the turn's person, which a tool reads from
  `ToolContext.user_id`; `ToolContext.conversation_id` is the conversation's
  key for a tool that keeps a thing to it.
- **Sharing tool settings.** `settings_cls` is declared per tool, but several
  tools may declare the **same class**: each gets its own instance, loaded from
  the same env keys — so a tool group with one config (one repo root, one base
  URL) just reuses one `BaseSettings` class. No per-tool duplication needed.
- **Not everything has to be a turn.** `AgentRuntime.run_stateless(profile,
  prompt)` is a one-shot, memoryless run — the runtime used as a plain function.
  It's the right tool when your app must control the prompt and the delivery
  itself: a `/summarize` handler that reads the thread through `ChatClient`,
  runs one stateless call, and posts the result with `ChatAdmin.post_ephemeral`.
  Deterministic where a turn depends on the model choosing a tool, and it leaves
  the agent's session untouched. Worked example: [commands.md](../../../docs/commands.md).
- **Built-ins see the profile dir.** The runtime process's cwd is the agent's
  profile directory; data outside it is reachable by absolute paths or your own
  typed tools — see [runtime-notes.md](../../../docs/runtime-notes.md) "Built-in tools & the
  working directory". A standalone app can also pass `cwd=` per turn on
  `run_stateful` for checkout-scoped runs (a resolved path; with the profile's
  `project_instructions` on, the prompt says what the folder's instructions are).

## Tools without a gateway

An application can run agents with the engine's tools and no chat platform at
all — a request/turn API of its own, a batch job, a test harness. The pieces it
needs are the ones a bot needs minus the gateway:

```python
from crucible import builtin_tools
from crucible.ports.chat.directory import AgentInfo, StaticDirectory
from crucible.tools import ToolWiring, build_registry
from my_app import my_tools

directory = StaticDirectory([AgentInfo(spec.name, spec.role, spec.description, "", "")])
tools = ToolWiring(settings.tools, registry=build_registry(builtin_tools, my_tools),
                   data_dir=settings.data_dir, interactivity_on=False, confirmations_on=True)
tools.enroll(spec, None)                       # no admin client: no chat
profile = replace(build_pi_profile(spec), env=tools.profile_env(spec) or {})
# A confined process reads the whole directory of each extension it loads:
# keep an extension of your own in a directory of its own.
runtime = PiRuntime(..., extra_extensions=[str(EXTENSION_PATH.resolve())])
runner = tools.build_runner(
    directory=directory, interaction_svc=None, dotenv_path=settings.dotenv_path,
    conversation_resolver=my_resolver,         # (agent, session id) -> SessionConversation
    tool_gate=my_gate,                         # your ToolApproving: however you ask a person
    clock=runtime,                             # the turn waits while they decide
)
tool_server = tools.build_server(
    runner,
    session_proofs=proofs,                     # the same SessionProofBook the runtime got
)
```

Give the runtime and the server **one** `SessionProofBook`
(`PiRuntime(session_proofs=proofs)` and `build_server(session_proofs=proofs)`):
the runtime issues each conversation's process a secret for its session, the
server believes a call's session id only with it. Without the book the id is a
claim any process of the agent could make — which, once a turn's scope carries a
credential, is another user's credential.

- `StaticDirectory` is the `AgentDirectory` for a roster fixed at composition.
- `interaction_svc=None` turns the widget/form tools off; a tool that requires
  them is not advertised.
- `confirmations_on=True` with your own `ToolApproving` is how confirmation
  works without a chat card: the server calls your gate, with the tool's
  preview and its `display_name`, and pauses the turn's clock through `clock=runtime` while it waits.
  The gate answers with a `ConfirmOutcome` (`crucible.approvals`): `ALLOWED`
  runs the call; `DENIED`, `UNANSWERED` and `NO_APPROVER` refuse it, and the
  server tells the model which it was — answer `UNANSWERED` for a silence, so
  the model asks the person again later instead of reading it as a no. A gate
  that decides not to ask at all — a budget of questions per turn is spent, a
  policy refuses the call outright — answers `NotAsked(reason)`, and the model
  hears `not asked: <reason>` with a note not to retry: the three outcomes are
  facts about a person, this one is the gate's own words.
- `conversation_resolver` maps the calling agent and the runtime session id a
  tool call carries — the same id you passed to `run_stateful` — to a
  `SessionConversation` (`crucible.ports.conversation`): channel and kind as
  the conversation is addressed on the gateway the last message came through,
  last speaker, files directory, or None for a session that is not that agent's.
  Over crucible's own session store, `conversation_lookup(attachments, store)`
  (`crucible.conversation_files`) is that resolver.
- **Per-turn data for tools — a credential the person sent with the message,
  say — rides in `IncomingMessage.turn` as a `TurnScope`.** Build one in your
  gateway or API handler (`TurnSecrets({"cookie": …})` for anything that must
  never be stored or printed — it shows its names, never its values, and
  refuses pickling), hand `AgentFlow(..., turns=TurnRegistry())`,
  `build_runner(..., turns=<the same registry>)` (and `build_server(..., turns=)`, for the model proxy) and
  `InteractionWiring(..., turns=<the same registry>)` (and
  `ChatFileService(turns=)` and `EngineDelegationService(turns=)`); the flow binds the scope to the conversation's
  session for exactly the turn, and a tool reads
  `ctx.turn` or `ctx.require_secret("cookie")` — a `ToolError` that tells the
  model to stop when there is none. `scope.flag("session_expired")` is how a
  tool leaves a note for the turn: when the turn is over — answered or failed —
  the flow posts one notice per flag, with the flag as its `code` and the
  sentence from `AgentFlow(flag_notices={"session_expired": "…"})` as its text
  (the flag itself when none is given). **After every turn** the flow tells
  your `AgentFlow(after_turn=async (ended: AfterTurn) -> None)` what ran:
  the agent, the gateway and the address it answered at, the person, the
  outcome and the flags its tools left — including the ones the engine itself
  leaves: a person's missing account at a provider a tool wanted is
  `connection_wanted:<provider>` (`wanted_connections(ended.flags)` in
  `crucible.ports.connections`), which the flow posts no notice for, so your
  hook can put a Connect button under the answer by the fact rather than by
  the model's words. The flags a trusted task's turn is left reach the
  asker's turn too, while it is still there. The registry also holds **where the
  turn answers** (`TurnPlace`: the gateway and the thread, bound whether or
  not the message carried a scope): the tool gate, the widgets, the UI bridge
  and the file service post there — in the thread under the person's message
  when a direct message is answered so (`DM_REPLIES=thread`) — and a widget's
  record keeps that thread, so a click resumes the turn in it. Without the
  registry they post at the conversation's standing address. The registry is
  also how the engine tells a running turn what happened to it: the tool gate
  feeds it `CallAwaiting(tool)` when a card is up (`ToolGate(events=turns)`,
  which `InteractionWiring(turns=)` does), and the flow has bound the turn's
  event observer, so the widget's counter and the http journal say "waiting
  for you" on that call. A program reading the journal acts on
  the code; a person reads the sentence. Chat gateways set no scope — nothing
  on Slack or Mattermost belongs to one turn — so the flow binds a bare one of
  its own, with a `turn_id` and nothing else: every turn has an id, which is
  what its telemetry events share.
- **An HTTP API for your own frontend** is what the `http` gateway is
  (`crucible.gateways.http`, contract in [http-gateway.md](http-gateway.md)):
  `HttpHub(host, port, callers, dispatcher=…, control=runtime,
  turns=HttpTurns(cards=store, traces=store))` plus, per agent,
  `HttpChatClient(hub.turns, name)` as the chat client and `hub.turns` as the
  flow's `tracer`; `GatewayFactory(http_hub=hub)` does this for a
  `GatewayConfig(kind="http")`. `cards` is where a conversation's cards raised
  on another gateway wait (`ports.held_cards.HeldCards`, which the store
  implements) — give it the store, or every replica shows only what its own
  turns raised; `traces` is where a turn's calls are kept once it has ended
  (`ports.traces.Traces`, the store again), read back by the token
  `turn.finished` carries after the journal is gone. An agent reached through
  the http gateway **and** a chat gateway hands the flow one tracer for both:
  `AgentFlow(tracer=TracerByGateway({"http": hub.turns}, default=ToolTrace(…)))`
  (`crucible.flows.tracers`) picks by the gateway the turn came through — the
  journal for an http caller, the widget under the reply in chat — by the
  gateway's name, never by the type of the chat client, so a client you wrap
  is still answered right. The piece that is yours is `callers`, a
  `CallerAuthenticator`: `TokenCallers` trusts a bearer token and two headers,
  and an application whose users prove themselves otherwise (a session cookie
  checked upstream) implements `authenticate(request, body) -> Caller | None`
  itself — and builds the `Caller.turn` scope there, so a credential that came
  with the request reaches the tools of that turn and nothing else. The hub
  fills `TurnScope.turn_id` with the turn's id (and builds a bare scope when the
  authenticator gave none), so a flow or tool keeping a transcript can key it by
  the same id the client polls — and leave out, on a reload, the stored answer
  of a turn the client is still replaying from its journal. `None` is
  the plain 401; raising `CallerRefused(status, code, message, **extra)` answers
  with the application's own status and code in the hub's error envelope
  (`jira_session_invalid`, `identity_mismatch`, `rate_limited`, …). What a
  dialog is and whether to keep one is the application's; the journal lives
  ten minutes past the turn. Your own endpoints (a transcript, "new dialog")
  go on the hub's port through `HttpHub(routes=…, middlewares=…)`, with
  `hub.caller()`, `hub.conversation_key()` and `hub.refuse()` for what the
  hub's handlers have; `hub.drain()` / `await hub.idle(timeout)` are the
  shutdown pair, and `HttpHub(readiness_probes=…)` gives your own dependencies a
  say in `/readyz` — see [http-gateway.md](http-gateway.md).
- **The engine as an MCP server for an agent outside** is the `mcp` gateway
  (`crucible.gateways.mcp`, [mcp-gateway.md](mcp-gateway.md)): `McpHub(host,
  port, authorization, store=…, public_url=…, tools=(AskAgentTool(),
  WaitAgentTool(), …), cards=…, routes=authorization.routes(), turns=…,
  replica=…, replicas=…, call_wait_s=45)` — `store` the engine's, where every
  replica reads a turn's record (`McpTurns`), `replica`/`replicas` which pod
  runs a turn and who is alive — plus, per agent,
  `McpChatClient(hub.turns, name, cards=hub.cards, asker_of=hub.asker_of)` and
  `hub.turns` as the flow's tracer for `"mcp"`; `GatewayFactory(mcp_hub=hub)`
  does this for a `GatewayConfig(kind="mcp")`. `authorization` is who holds a
  bearer token (`Authorization.authenticate(request) -> McpCaller | None`):
  `AuthorizationServer(store, connections, public_url=, clients=,
  sign_in_providers=, consent_page=, subject_of=, grant_policy=)` (`crucible.mcp_authorization`,
  a module over the gateway and the connections) is the engine's own — the
  OAuth metadata, `/authorize`, a sign-in at one of your connection providers
  as a sign-in connect (`CallbackServer(sign_ins=authorization)` carries the
  person from the callback to the consent page), `/token`, `/revoke`, the
  records in the store (`McpGrants`) — and a deployment with an authorization
  server of its own implements the port instead. Yours: the clients
  (`ClientRegistration`: a name for the consent page, the redirect addresses,
  loopback or not), whom a sign-in makes the person (`async subject_of(connected,
  request) -> SignedIn | web.StreamResponse`: make `SignedIn.subject` what your
  `PersonKey` can match with the chat user, or the person cannot answer the
  cards their MCP turns raise; a response is your own refusal page), whether
  a grant still holds at each refresh (`grant_policy=`,
  `GrantPolicy.still_holds(grant) -> GrantStanding`, for a person who left or
  lost the group), the consent page (`ConsentPage`; the plain one otherwise —
  a page setting a content-security policy of its own opens `form-action` to
  `consent.redirect_sources`, `form_action_policy`, or the code never reaches
  the client), which scopes the deployment offers at all (`scopes=`,
  `read` alone for one that only reads), where cards go (`ApprovalCards`:
  `post_confirmation(asker, card, actions, origin=, callback_url=)` answering
  with your post id — `origin` is a `CardOrigin`, the conversation's key, its
  handle and the turn's id, for the card's context — `update_confirmation`,
  `retract`; a direct message in the person's chat, whose click your gateway
  hands the dispatcher as any card's — a card with fields (`card.inputs`,
  below) is answered with `resolve_approval(..., answers=)`; `None` refuses every tool that needs a
  yes, and so does a `read` token whatever is wired), the tools
  (`McpGatewayTool`: `name`, `description`, `input_schema`, `scope` — `read`
  or `act` — `long_running`, `conversation_argument`, `title`, `annotations`,
  `run(call)`; `GatewayCall.ask` runs an agent's turn as the person, `wait`
  waits for a conversation's turn, `progress` tells the client, `CallFailed`
  is `isError`), the agent's answer as the client reads it (`presenter`), and
  `McpScopeEntitlements(spec_of, registry, inner=…)` as the gateway source's
  inner for the read door (it asks `inner` with the ceiling as it came and
  takes the asking tools from the answer); `grants_of(subject)` and
  `revoke(subject, grant_id)` on the server for an account page. Tokens live an hour (`access_ttl_s`), the grant
  twelve hours unused and a week at most (`grant_idle_s`, `grant_max_s`); the
  audit is the logger `crucible.mcp_authorization.audit`, the telemetry event
  `McpGrantChanged`.
- **Your own program, following its turns.** The ws gateway is
  `WsHub(host, port, services, directory=…, attachments=…, keying=…,
  dispatcher=…, deltas=…, roots=…, journal_retention_s=600,
  events_kept=500, outbox_frames=1000)`
  (`crucible.gateways.ws`) plus, per agent, `WsChatClient(hub, name)`;
  `GatewayFactory(ws_hub=hub)` does this for a `GatewayConfig(kind="ws")`.
  `dispatcher` answers the cards of a service that speaks protocol 2 (`None`:
  interactivity off, every `action` answered `not_available`); `deltas` is the
  `Deltas` each service may be granted, by name (none when absent) — its
  text, its thoughts and its built-in tools' output (`tool_output`), as
  `Settings.ws_service_deltas()` reads them from `WS_SERVICE_DELTAS__<NAME>`
  and `WS_SERVICE_TOOL_OUTPUT__<NAME>`; `roots`
  the folders each service's message may name as `cwd`
  (`crucible.gateways.working_dir.working_dir_within` is the check, a
  `WorkingDirRefused` with code `cwd_not_allowed` or `cwd_refused` its
  refusal, and `ConversationFolders` what both hubs remember a
  conversation's folder in); `journal_retention_s` and `events_kept` bound
  each conversation's journal, in seconds per event and in events;
  `outbox_frames` bounds what waits to be sent on a protocol-2 connection
  (past it deltas and tool output are dropped, and an event that finds no
  room closes the connection, for the service to catch up with `subscribe`).
  `TokenCallers(callers, roots=…)` does the same for
  an http caller, `Caller.roots` for an authenticator of your own. The
  journal both gateways — and mcp — keep is `crucible.gateways.journal`
  (`TurnJournal`, the `EV_*` words, `STARTED_BY_*`, `wire_card`,
  `wire_action`, `journal_call_event`), and a card's control is answered the
  same way for both by `crucible.gateways.controls` (`control_value`,
  `answer_control`, `ControlRefused`).

  The chat client is also a `TurnFollower` (`crucible.ports.following`), and
  the flow is handed it by the gateway's name, as a tracer is picked:
  `AgentFlow(followers={"ws": chat})` (`GatewayHandle.follower` is the one
  the factory built; none by default, and a gateway with none is followed by
  nobody, whatever its chat client can do). The flow asks `follow(msg,
  turn_id)` of the follower for the turn's gateway as each turn begins — before the
  admission, so a turn not admitted is followed to its end too — and, when it
  answers a `FollowedTurn`, tells it every event of the turn (`on_event`, after
  the trace), runs the turn with that follower's `deltas`, and awaits
  `end(outcome)` once the answer and the notices are out; an `end` that
  raises costs the turn nothing. `deltas` reaches the runtime as
  `AgentRuntime.run_stateful(…, deltas=Deltas(text=…, thoughts=…))`
  (`crucible.ports.agent`; `NO_DELTAS` by default): asked, a runtime sends
  `TextDelta(message_id, text)` and `ThoughtDelta(message_id, text)` as the
  model writes — a new `message_id` per stretch between tool calls, the
  finished text still arriving as `TextProgress` and the result — and the
  flow hands them to the follower alone: not the trace, the turn's log, the
  telemetry or a chat. A runtime of your own must accept the parameter; one
  that sends no delta honours it. `Deltas(tool_output=True)` asks for what
  the runtime's built-in tools did, as `ToolOutput(call_id, tool, form, …)`
  — `OUTPUT_TEXT` and `OUTPUT_TERMINAL` with `text`, `OUTPUT_DIFF` with
  `path`, `old`, `new` (`crucible.ports.agent.events`) — the one result that crosses the port, sent only for
  the runtime's built-ins (never an engine tool's) and handed, like a delta,
  to the follower alone. Every turn's events also say more about a built-in
  call: `ToolStarted.kind` (one of `TOOL_KINDS`, `""` when the runtime
  cannot say), `title` and `locations`, empty for the engine's tools; and a
  runtime that keeps a plan for the model sends `PlanUpdated(entries)`
  (`PlanEntry(content, status, priority)`, the whole plan each time), which
  `journal_call_event` writes as a `plan` event. Since such a client follows its turns
  itself, give its gateway no trace: `TracerByGateway({"ws": None, …},
  default=…)` names a gateway that gets none, the default notwithstanding.
- **A server on a port the system picks.** `WsHub`, `HttpHub`, `McpHub`
  and `ToolServer` built with port `0` listen on one the system chooses; their
  `port` property says which once `start()` has run (the configured one
  before), and their start lines in the log name it — for a test, or a
  program that runs the engine beside itself.
- **A message joins the running turn.** `MessageCoalescer(join_running_turns=True)`
  puts a message that arrives mid-turn to that turn (`join`, `JoinableSink`)
  instead of queueing it: the flow renders it as the speaker line a prompt
  would carry and hands it to `RuntimeControl.join_turn`; the model reads it before
  its next call (after the tool calls in flight, or after the answer it is
  writing — at once, where the runtime cuts that answer short:
  [runtime-notes.md](../../../docs/runtime-notes.md)) and the turn goes on to answer it. The flow posts what the model had
  written before the read as an answer of its own (`Answered`), asks the
  model to wrap up again if the turn is already past its wrap-up time (the clock
  stays the turn's), and a message the turn ends without reading comes
  back (`Joined.read` False — the flow decides by `MessageRead`; the runtime's
  own account is `AgentResult.unread`) — the coalescer queues it as the next
  turn. Only the turn's own person's message joins: the turn was admitted and
  entitled for them, so another person's words in a shared channel wait for a
  turn of their own. A flow of your own in front of the engine's implements
  `join(msg, chat) -> Joined | None` and hands on to `AgentFlow.join`; one
  that does not is never asked, and the message queues as before. The check
  of who may join is the flow's (`AgentFlow.join` compares the author with
  the turn's), so a sink or a gateway calling it directly need not repeat it. The http hub
  has the same switch (`HttpHub(join_running_turns=True)`,
  [http-gateway.md](http-gateway.md)); `impi` reads `JOIN_RUNNING_TURNS` for
  both. Off by default.
- **A gateway of the application's own.** A gateway the application builds
  (a chat of its own, a kiosk) has a kind of its own — a lowercase letter, then
  letters, digits, `-` and `_`, and not one of the engine's. Say it in
  `Settings.app_gateways` (`APP_GATEWAYS`, CSV, checked as the settings load):
  only then may a profile name it in `runtime.tools_by_gateway`, and
  `TOOL_MAX_GRANT_S_BY_GATEWAY` key it; an unsaid kind there is still a typo,
  refused at load. Pass `settings.app_gateway_kinds()` to
  `FsProfileStore(app_gateways=)`.
- **A rule over every call of a tool.** `ToolWiring.build_runner(...,
  call_policies=[...])` takes `ToolCallPolicy`s (`crucible.ports.tool_policy`),
  asked of every call of an engine's tool on every path — the model's call,
  a program's (`run_python`), a call in a turn another agent handed a task to,
  an MCP server's tool through the engine — and of a tool added later without
  a second edit. `before(call)` — a `ToolCall`: the agent, the tool, the
  arguments, the conversation, its gateway, the turn and its attributes,
  whether a program made it — answers `Allow`, `Refuse(reason)` (nothing runs;
  the model reads the reason) or `Rewrite(args, note=)` (the call runs with
  `args`; `note`, when given, is told the model beside the result — say so
  when you narrowed its query, or it reads a result that does not match what
  it asked); it runs before the tool describes the call, so a card shows the
  arguments as you left them. `after(call, result)` answers `Allow`,
  `Refuse(reason)` or `Replace(result)` and sees the result as the tool
  returned it, before the engine marks text other people wrote. A refusal
  after the call does not undo it — `after` is for what a call reads.
  Policies run in order, each seeing what the one before made of the call;
  the first refusal ends it, and a policy that raises refuses. The answers to
  a card's fields (`CardInputs.apply`, below) are not judged again. A policy
  does not see a runtime's built-in tools nor an MCP server the runtime
  reaches itself: an agent with a shell and the network can reach a system
  around it, so a rule on what a person may read is only as tight as that.
  `after` sees a result only: a call that fails reaches the model with the
  tool's own error (and the rewrite's note). On a call a program made, the
  note rides with the program's answer (`call_notes`). The telemetry says
  `call_refused` and `result_refused`. None by default.
- **Fields on a confirmation card.** `InteractionWiring(card_inputs=)` (or
  `ToolGate(card_inputs=)`) takes a `CardInputs` (`crucible.ports.card_inputs`):
  for every call of an engine's tool that needs a yes, `inputs(call)` — a
  `ToolCall`: the agent, the tool, the arguments as your call policies left
  them (the model's, without any), the conversation,
  its gateway and turn — answers the fields to ask beside yes or no (a `Form`
  of `select`, `radio`, `bool`, `text`, `textarea`, `number`; a select's
  `choices` are `Choice(label, value, group)`, each field starting at its
  `value`), or None for a card without any; `apply(call, answers)` gives the
  arguments the call runs with, or `Refuse(reason)`, told the model. The model
  never fills a field: an answer is the person's, or the value you started
  the field at — start it at what is safe (a profile no wider than the
  turn's). The engine checks every answer against its field before you see
  it. On Slack and Mattermost the card shows what is chosen with the button
  that opens the fields as a form beside it, apart from Allow and Deny (on
  Slack under the facts, on Mattermost under the card's text) — labelled with
  the form's `open_label` ("Change profile…"; at most 75 characters, or the
  call is not asked), "Change…" without one; once the card is answered, what
  was chosen is among its facts. The card is drawn again with the new answers
  (one shown to the person alone cannot be: they are told what they chose);
  on http, ws and your `ApprovalCards` the card's `inputs` and `answers`
  travel with it and the answers come back with the click. A form submitted
  with an answer the card does not take keeps the dialog open saying so on
  Mattermost, and closes with a private note on Slack; once the card is over,
  pressing the button says there is nothing left to change. A call your
  application granted ahead (`ToolGate.grant_call`) runs with the fields'
  starting answers. "Allow for a while" keeps the answers: a call under the
  window runs with them when they are still among its own options, and is asked
  about afresh when not.
  A runtime's built-in tool's card has no fields (the runtime makes that call
  itself). A field's answer travels between replicas with the card's token.
- **An answer judged before it is posted.** `AgentFlow(answer_judge=)` takes
  an `AnswerJudge` (`crucible.ports.answer_judge`): its `judge(audience, text,
  rewrite)` is asked of every answer a turn would post — who will read it
  (`AnswerAudience`: the agent, the gateway, the conversation, its `kind`,
  whether it is `direct` — only the person and the agent read it — and who
  asked), what it says, and which writing it is (0 for the first). `Pass`
  lets it go; `Revise(reason)` has the model write it again in the same
  session, the reason told as the application's (not a person's), up to
  `max_rewrites` times (`DEFAULT_MAX_REWRITES`, 2), after which the answer is
  held back with `WITHHELD_TEXT`; `Withhold(text, private=)` posts `text` in
  its place and, when the application gives one, `private` to the person who
  asked alone, where the gateway can reach one (`WhisperedNotices`: an
  ephemeral post on Slack and Mattermost, the asker's journal on http, a
  `notice` with `for_user_id` on ws) — where it cannot, `private` is not sent.
  A judge that raises, or answers anything but those three, holds the answer
  back. While a judge is set, the text and reasoning deltas of a followed turn
  are not sent (the answer could not be judged after a client read it); the
  steps, the model's remarks between its calls and a built-in tool's output go
  as they go. An answer the model gave mid-turn (`Answered`) is judged too,
  and held back rather than rewritten; a turn the person stops posts only
  what the judge lets go. `run_turn` on http answers with what was posted, and
  so do the telemetry and `after_turn`; the usage of every writing counts.
  Each writing judged is an `AnswerJudged` telemetry event. None by default:
  every answer goes as it is.
- **One agent, several gateways.** Build one `AgentFlow` and one
  `MessageCoalescer` per agent and hand every gateway's `create_gateway` the
  same coalescer; register the agent's presence as `AgentSink(sink,
  gateways={kind: chat}, default=kind)`. Enrol the agent once per gateway
  (`ToolWiring.enroll(..., gateway=kind)`): the token is the agent's, the
  admin client and the capabilities are the gateway's, and the server checks
  the conversation's own gateway on every call — and a conversation is told
  only of the tools its gateway can carry out (`ConversationProfiles.build(...,
  gateway=)`), so a model there does not reach for a widget it would be refused. Log every gateway in and give
  the flow each identity (`add_identity`). When a thread in one chat and a
  dialog in another are one conversation to the person, say so with a
  `ConversationKey` (`ports.chat.keying`) given to the flow, the coalescer and
  the gateways (`GatewayFactory(keying=…)`, `InternalRoutes(keying=…)`) —
  `AuthorKey` is the ready one that makes a channel or a thread a conversation
  per person who speaks there, where an agent acts with people's own
  credentials. A keying implements `key(agent, msg)` and `one_persons(agent,
  msg)` — whether the conversation is one person's own; the flow writes
  the answer on the turn's scope (`one_persons`) for the tools that act as the
  person (`acts_for_one_person`, `ports.delegation`); the
  engine then runs them through one runtime session, keeps the conversation's
  address on each gateway and saves what people attach under that key, where a
  tool's files directory is. The same person also carries a
  different id on each gateway; `PersonKey.key(gateway, user_id)` (same module,
  given to `InteractionWiring(people=)` or straight to `ToolGate` and
  `InteractionDispatcher`) says which ids are one person — the one place the
  engine compares people is who may answer a confirmation card, and with it a
  card for a turn started from a web panel is answered by the same person's
  click on its Slack copy. Without one, each platform id is a person of its
  own. `impi` wires all of this from
  `AGENTS_GATEWAY__<AGENT>=mattermost,slack`.
- **A click that carries data.** An `Action` has three strings for three
  readers: `label`, what the person sees on the control and what the message
  says they chose afterwards ("Selected: Approve"); `value`, what the agent
  hears as the click's text; `data`, the application's own — the id of the
  plan being approved — shown to nobody and carried with the click. The
  synthetic message the click becomes has `click: Click(action_id, data,
  interaction_id)` (`crucible.ports.chat.types`) beside its text; a flow or a
  handler of the application's reads `msg.click.data`, the model never sees
  it. Buttons carry `data` on both chat gateways, menus on Mattermost only
  (a Slack menu has nowhere to put it); at most `ACTION_DATA_MAX` (256)
  characters, since a Slack button carries everything in one bounded value —
  and not a secret: on Slack it sits in the message's own blocks.
- **A Slack app of your own.** The Slack gateway runs on a Bolt `AsyncApp`;
  by default the factory builds one from the agent's bot token. An application
  with a Home of its own, commands or views beside the engine's hands the app
  in instead — `GatewayFactory(slack_apps={"<agent>": app})` — with its own
  listeners already registered on it. Bolt gives a request to the first
  listener that matches, in order of registration, so what the application
  registered before handing the app over is its own; the gateway then takes
  the `message` event, the agent panel's events (`app_home_opened`,
  `app_context_changed`, `agent_session_stopped`,
  `agent_session_title_changed`), engine widgets (`cruxw…` actions, the
  `crux_form` view), the prefixed shortcuts (`SLACK_COMMAND_PREFIX`), every
  slash command not taken before it, and `reaction_added`. What the Home
  shows is the application's: give the factory a `SlackHome`
  (`crucible.gateways.slack`) with `slack_home=` — `opened(user_id, tab,
  publish)` is handed `views.publish` for the person who opened it
  (`PublishHome`: a coroutine taking the view as Slack takes it, `type: home`,
  blocks, `private_metadata` …) and publishes what it wants, when it wants,
  and what it wants instead when Slack refuses a view (`invalid_blocks`);
  `context_changed(user_id, context)` hears what the person looks at. Without
  a `SlackHome` the events are acknowledged and nothing is shown. A chat client that has a view of the conversation beside its
  messages implements `ConversationView` (`ports.chat.client`,
  `set_busy(ref, busy)` and `set_waiting(ref, waiting)`): the flow marks the
  conversation busy for the turn and free after it — Slack's agent session
  shows its indicator and Stop button, whose press ends the turn as `/stop`
  does — and the tool gate marks it waiting while a confirmation card is up
  (Slack: the session `suspended`, its own status for "cannot go on until the
  user intervenes") and busy again once it is answered.
- **Tools from MCP servers.** `crucible.mcp` ([mcp.md](../../../docs/mcp.md)) is a source
  of tools for the registry (`connect_hint=` is what a tool tells the model to
  tell a person whose account is missing, in your words — where to connect in
  your application): `mcp = McpServers(McpLibrary(Path(agents) /
  "_mcp"), values)` reads the servers an operator declared and their pinned
  snapshots, `values` being what a `${MCP_…}` in a server's entry is filled
  from (`impi`: `Settings.mcp_values()`, the process environment then `.env`);
  `build_registry(builtin_tools, my_tools, mcp.registry_tools())` puts their
  tools beside yours as `mcp__<server>__<tool>`, and `runtime.tools` may name a
  whole server as `mcp__<server>__*`. At start,
  before the tool server:
  `report = await mcp.start()` connects every server and compares its tools
  with the snapshot; `tools.add_tools(report.added_tools)` takes tools pinned
  since the registry was built — first, so the rest can name them —
  `tools.withdraw(report.withdrawn_tools)` takes the
  changed untrusted ones out of every allowlist and manifest,
  `tools.restore(report.restored_tools)` hands back what a review pinned
  again, `tools.refresh_manifests()` when `report.refreshed` names a trusted
  server whose definitions moved (`report.connected`, `unreachable`,
  `unpinned`, `skipped`, `left_to_person` are for the log). The same four
  calls apply every later `CheckReport`: run `mcp.run(interval_s, apply)` as a
  supervised loop (it rechecks on the timer and when a server says its tools
  changed, and pins what a person's listing found on a trusted
  `list_as: person` server — without the loop that is never pinned) and
  call `mcp.recheck(reviewed=True)` on your reload signal, before the profiles
  are re-read — the one check that reads the snapshots from disk again. At
  stop, `await mcp.stop()`. A tool
  whose header is `${connection:<provider>}` needs `connections` on the tool
  server and acts only where the conversation is one person's own — a direct
  message, or one kept per author (`acts_for_one_person`).
  **A server that lists its tools to a person** (`list_as: person`) gives each
  conversation the tools the server lists the person whose turn it is, and
  that is an `EntitlementSource` of the library's:
  `PersonListingEntitlements(mcp, spec_of, connections_of, one_persons=…,
  connect_hint=…, inner=your_source)` (`crucible.mcp`). `connections_of(agent,
  msg)` is the person's `ConnectionAccess` for the message that opens the turn
  — the accounts a tool of that turn would be handed, by your rule of who a
  message is from — or None where it acts for nobody; `one_persons(agent,
  msg)` says a conversation your keying keeps per author is one person's own.
  Put it where the flow's source goes — inside `GatewayEntitlements(spec_of,
  inner=…)` when the profile narrows by gateway — and your own source as its
  `inner`: where the person lacks any of a server's tools it is handed
  `tools=` the exact names they have (`mcp__<server>__*` spelled out),
  otherwise the ceiling as it came; it narrows further, and its instructions
  come first. Lists of tools met this way keep a server's pattern against names:
  `("mcp__gl__*",)` and `("mcp__gl__echo",)` allow `mcp__gl__echo`
  (`shared_entitlement`). Without the source such a server's pinned tools are
  shown to everybody, and the server refuses the ones a person lacks. The
  listing itself is `await mcp.listed_to(server, grants)` →
  `PersonListing(tools, refused, unreviewed)`, should you need it elsewhere
  (`tools` None: no answer — or a trusted server's tools a moment before
  they are pinned; `unreviewed`: it listed tools kept from the person until
  they are pinned); `mcp.forget_listing(server, grants)` has the
  next turn ask again. Give `spec_of` the agent's profile **as it is at the
  turn** — the one a reload put there — not the one your wiring started with.
  Taking the listing calls `access.grant(provider)` once per provider at the
  turns that list (not while a listing is fresh): a store read, a renewal
  when the token has run out, and — where your `Connections` reports grants
  to telemetry — a `grant` event per call.
  Such a server has no tools until it is pinned with a person's account; the library
  logs that and leaves the command to you: grant the token
  (`Connections.grant(owner, provider, via=crucible.connections.audit.VIA_COMMAND, purpose=…)`, audited),
  fill the headers (`crucible.mcp.tools.connection_headers`), list
  (`crucible.mcp.service.take_snapshot(server, values, headers=…)`) and save
  the snapshot (`McpLibrary.save_snapshot`) — joined to the one it had, where
  the server lists different people different tools and the person you list
  as sees a part. A tool such a server lists a person that is not pinned as
  listed is said in the log (WARNING, once per definition) and shown to
  nobody until then. What you print of a server for the operator is a
  stranger's text on its way to a terminal: write its control characters out.
- **Telemetry.** Every producer takes a `Telemetry` (`crucible.ports.telemetry`;
  [telemetry.md](telemetry.md)): `AgentFlow(telemetry=)`,
  `tools.build_runner(telemetry=)`, `InteractionWiring(telemetry=)`,
  `McpServers(telemetry=)`, `Scheduler(telemetry=)`,
  `Connections(telemetry=)`, and `tell_engine_state(...)` as a supervised
  loop for the timer. Build one receiver — `impi`'s `LogTelemetry`, the
  ready-made `OtelTelemetry` ([telemetry.md](telemetry.md)), or your own
  `record(event)` that feeds an exporter or a table; several as one with
  `Telemetries(a, b)` — and hand the same instance to all of them. None of them needs one; without it nothing is told.
- **A person's file in an MCP call.** A tool whose argument the server's
  schema declares as content (`contentEncoding: base64`) takes a file the
  person attached ([mcp.md](../../../docs/mcp.md)). Two wires carry it: `build_runner(
  received_files_for=attachments.received_files_for)` gives the tool the
  record of what the conversation received, and `AgentFlow(file_keeper=
  attachments)` moves a file a gateway saved under another key into the
  conversation as the flow keys it. Without the first, such a tool answers
  that the engine keeps no files.
- **Several engine processes.** A chat connection the platform pushes events
  into — a bot's websocket, Slack's Socket Mode — must be open in one process
  at a time: the platform hands each event to one of its open connections by
  its own choice, so two replicas would split a conversation between two
  runtime memories. Wrap such a gateway in `LeasedGateway(gateway, store,
  name="gateway:slack:<agent>", owner="<host>:<pid>")` (`crucible.gateways`):
  it runs the gateway only while it holds the named lease in the store
  (`ports.lease.Leases`, implemented by the relational and MongoDB stores,
  compare-and-swap), renews it every 10 s for 30 s, closes the connection when
  the lease is lost and queues up again; a replica that stops renewing — a
  crash, a rollout — is replaced within one lease. Sending needs no connection
  and works from every replica. What moves with the lease: the Slack
  conversations' turns run on the holder, whose disk may not have their
  runtime memory — such a turn starts over with the history
  (`HistorySource`), as a rescheduled pod does; a card waiting on the old
  holder expires with it. `impi` wraps its Mattermost and Slack gateways this
  way; on one process with a SQLite file the lease is always its own.
- **Several engine processes, one conversation.** Beyond the connection, two
  things are one process's and not the store's: the runtime's memory of a
  conversation (its session files) and the questions a turn is waiting on (a
  card's token lives where the card was posted). So a conversation has an
  **owner** (`ports.replica`): the replica whose runtime holds it. Give each
  process a `Replica(id, url)` — a random id, its own address on the http hub's
  port — and wrap each agent's flow in `OwnedFlow(flow, store, replica,
  forwarder, agent=…, forwarded={"mattermost", "slack"})` (`crucible.flows`):
  before a turn it claims the conversation in the store (`claim_conversation`,
  compare-and-swap); free, lapsed or its own, the flow runs here; another live
  replica's, the batch goes to that replica's hub (`HubForwarder`, over
  `InternalRoutes` mounted on its `HttpHub(routes=…)`) and the turn's outcome
  comes back. A message through a gateway that only this process can answer
  from — a request a balancer pinned here, a websocket open here — is not in
  `forwarded`: it takes the conversation over, and the owner's memory being
  older than the conversation is what the catch-up above covers. A replica is
  alive while its `ReplicaHeartbeat` (`crucible.replica_heartbeat`) renews the lease
  `replica:<id>` with its address; stopping releases it, so a clean shutdown
  hands its conversations over at once. Clicks follow the same idea: every
  token the gate and the widget bridge mint carries the replica's id in front
  (`tag_token`), and the dispatcher, finding nothing waiting for a token
  another replica minted, hands the click to that replica (`ClickForwarder`)
  and answers with what it did — and asks it, the same way, whether a person
  may answer a card it holds before the card is shown (`ask_may_answer`), and
  for a card's fields for a person to change (`ask_card_form`). One
  shared secret guards the internal routes,
  on the hub's own port. `impi` turns all of this on with `REPLICA_URL` and
  `REPLICA_TOKEN`; with either unset nothing is owned or forwarded.
- **Testing without a model.** `crucible.runtimes.pi.testing.ScriptedHost`
  replaces the runtime's process and nothing else. Hand it to the runtime as
  `PiRuntime(hosts=HostRouter(ScriptedHost(script)), …)`, where
  `script(request, message)` returns a `ScriptedTurn`: the `text` the model
  answers with, the `tool_calls` it makes first (`ToolCall(name, args)`), or
  an `error` its service failed with. The runtime, its sessions, the spawn
  request it builds and your tool server stay the real ones. A tool call goes
  over HTTP with the token, the session id and the session proof the process
  was given, as the runtime's tool extension sends them, so the allowlist,
  the proof check and the confirmation gate are all exercised. A turn that
  decides on what a tool answered is a coroutine with a third parameter,
  `script(request, message, tools)`: `await tools.call(ToolCall(…))` sends
  the call there and then and returns its `ToolOutcome` (status and body),
  so the script can branch on it before it answers. A `ToolCall(headers=…)`
  replaces the headers the process was given — another session's id, a proof
  of its own making — for the test that the server turns such a call away.
  `host.opened` holds every spawn request, `host.tool_outcomes` what each
  call came back with.
- **Stand-ins for your tests.** `crucible.testing` ships the ones the
  library's own tests run on: `chat.FakeChat` (a `ChatClient` that records
  what it was told), `presence.presence_of(chat)` (an `AgentPresence` over
  it), `slack` (the Web API, the app and the poster, with the `slack` extra),
  `connections` (`MemoryConnectionStore`, `MemoryLinkStore`, a
  `FakeOAuthProvider` that issues and rotates tokens, a
  `FakeCredentialProvider`), `directory.SAMPLE_AGENTS` (two agents for a
  `StaticDirectory`), `mcp_http.FakeMcpHttp` and `mcp_stdio_server` (an MCP
  server over each transport), `sql` (a row reached past the store's port, a
  SQLite file of an earlier version), `servers` (`free_port()`,
  `serve_app(app)` on a port the system picks) and `waiting.wait_until()`
  (wait for the condition, not for long enough). `crucible.runtimes.acp.testing`
  stages the ACP adapters as npm lays them out, for a test of a login or a
  health check. They are what the library's suite uses, so they follow the
  ports as the ports change.
- **Acting as the person, at their own provider.** `crucible.connections`
  connects a person's account at an OAuth provider once and hands a tool
  their token on every turn, refreshed when it is about to end; the model
  never sees it. Yours: the `OAuthProvider` (one per provider) — or a
  `CredentialProvider` for a system with no OAuth, whose people make a
  credential themselves (a personal token, an API key): `hint` says where,
  `identify(credential)` asks the system whose it is;
  `HttpCredentialProvider(CredentialConfig(whoami_url, hint, auth))` covers one
  that answers an HTTP "who am I", the credential as a bearer or as basic auth —
  who the owner is, where the provider sends the person back (you call
  `finish(state, code, owner=…, facts=…)` from there — `CallbackServer(…,
  start_again=…)` is the ready route with a plain page, told what its "try
  again" should say; for a credential provider `begin` answers with the form's
  address instead, `Connections(credential_form_url=)` — `<public>/connect` —
  which `CallbackServer` serves at `/connect/{state}`: `form_of(state)` gives
  the page what to draw (`CredentialForm`: the provider, its hint, where to post,
  the secret the form hands back) and `finish_with_credential(state, credential, csrf,
  owner=…, facts=…)` finishes it; your own page is `CallbackServer(…, page=)`, a
  `CallbackPage` whose `form(CredentialForm, request)` draws that form (a password field
  named `credential`, a hidden `csrf`, autocomplete off, and `owner` — whom
  the link was made for — said on the page, so a forwarded link is seen for
  what it is) and whose `render(outcome, request)` gets a `CallbackOutcome` — the
  `Connected` record when it went through, else the word for why (`denied`,
  `expired`, `foreign`, `rejected`, `forged`, `credential_rejected`,
  `account_refused`, `not_a_connect`, `no_code`, `provider_unavailable`,
  `failed`) with `account`/`detail` for a
  refused account, and `start_again` — and answers with a response of its own:
  its words, a picture, its own content-security policy — both methods are
  asynchronous and get the request, so a page may carry the person on: a
  connect of several steps (the provider's consent, then a sign-in that names
  the person) answers the first with a redirect and a cookie of the
  application's own for the step, and reads that cookie when the person comes
  back; the flow adds the no-store/no-referrer/nosniff headers, and the strict
  policy, where the page set none; `account`, `detail` and the connected account's names are the
  provider's words — escape them), and
  an `AccountPolicy` whose `refusal(owner, provider, account, facts)` says why
  an account may not be bound to that person, or None (`account.extra`
  holds the userinfo fields the provider was asked to keep,
  `OAuth2Config.account_extra` — a groups claim); `facts` is what your
  route knew about the person when it finished the connect (an email, a
  realm), passed as plain strings rather than through a context variable
  around the call. When whom a connection belongs to is known only once the
  provider has named the account — one person reached through several chats,
  keyed by that account — a `ConnectionOwner` (`Connections(owners=)`)
  answers `owner_of(started_by, provider, account, facts)` with the owner to
  save it under; `Connected.started_by` still says whom `begin` started it
  for, so the application can bind the chat user to the person. A connection
  made before the rule existed is handed over whole with
  `move(owner, provider, to=…)` (its grant, version and lease; never a copy,
  since a rotated refresh token leaves two records of one grant killing each
  other) — False when the new owner already has one, which is yours to
  resolve. Tokens your application obtained for the person itself — from a
  system they already signed in to, with no consent page and no form — are
  kept with `connect_with_tokens(owner, provider, tokens, facts=…)`: the
  provider is still asked whom they belong to, the rest is a connect's, they
  are handed over rather than shared (the engine renews and, in the end,
  revokes them), and nothing revokes them if they are refused
  ([connections.md](../../../docs/connections.md)).
  The consent URL `begin` returns goes to the
  person privately: whoever holds it can finish the connect. Seal with
  `FernetSealer(keys)` (`crucible-kit[connections]`); the first key seals, every
  key opens. `OAuth2Provider(OAuth2Config(...))` covers a provider that
  speaks the standard (`gitlab(base_url, …)` is GitLab). A tool reaches the
  person's connections as `ctx.require_connections()` — `grant(provider)` for
  the token, `forget(grant)` after a 401 — and declares `CAP_CONNECTIONS`;
  wire `ToolWiring(connections_on=True)` and
  `build_runner(connections=connection_access(service, owner_for))` (and
  `build_server(..., connections=)`, for the model proxy), with
  `owner_for(agent, user_id, turn)` saying whose connections a turn uses — or
  None where nobody's: a gateway whose user ids your calling programs assert,
  a turn no person started (mark yours in its `TurnScope`). The access a turn
  gets flags that turn `connection_wanted:<provider>` when `grant` finds no
  account, for your `after_turn` hook (above). What a tool sees
  (`ConnectionAccess`, `TokenGrant`, `ProviderAccount`) is
  `crucible.ports.connections`, so the tool layer never loads the store. Name
  your settings families in `Settings.APP_SECRET_PREFIXES` (and
  `FsProfileStore(app_secret_prefixes=…)`), so no agent can be handed them
  by a pattern.
  To tell the person where they started that it worked, pass
  `begin(owner, provider, return_to=…)` — opaque to the library, kept with
  the link — and `Connections(on_connected=…)`, which is handed a
  `Connected` carrying it once the connect is stored. `Connections(on_ended=…)`
  is handed an `Ended` (owner, provider, account, `reason` — `REASON_*` in
  `crucible.ports.connections`: `rejected` by the provider at refresh,
  `expired` with nothing to renew it with, `forgotten` after a 401,
  `disconnected`, `unreadable`) whichever way a connection ends; a tool's
  `NotConnected.reason` says the same at the moment of refusal, `never` when
  nothing is there. A provider of your own whose credential must be renewed
  implements `RenewingCredentialProvider` (`redeem`, `renew`, `identify`; what
  it issues is an `Issued`: `secret`, `keep`, `expires_in`), and the engine
  keeps and renews it as a grant; call `renew_idle(timedelta)` from a loop of
  yours for a system whose `keep` lapses unused. `accounts_at(provider,
  connected_before=)` lists a provider's connections for a rule that ends
  them by time or by membership. A screen that started
  it knows its own message from `ScreenState.post_id` (set on every click)
  and redraws it through `redraw_screen`. A screen that shows a person's own
  things declares `direct_only = True` and is refused outside a direct
  message however it is opened; `InteractionService.open_screen(…, data=…)`
  opens one at a state of the engine's choosing.
- **Keeping secrets out of the log.** `crucible.redaction.ScrubbingFilter`
  on each handler of the root logger scrubs every record. It replaces the
  value and keeps the name for: the tool token and session proof by header
  and by variable, a receiver's secret path, bearer and Slack tokens, OAuth
  values, credentials in a URL, private keys. `scrub_data` does the same
  through an error report, so `before_send=lambda event, hint:
  scrub_data(event)` covers Sentry without crucible depending on it. Your
  own patterns go in `extra=`; a pattern's first group is kept. `impi` and
  `ward` install the filter at startup.

## Why not a `build_engine(config)`?

Because apps diverge: a different app may want different interactivity, different
tool gating, a different runtime backend, or a different agent-selection policy.
The wiring helpers keep the common path short while leaving you free to bypass any
of them and wire the pieces by hand. That composability is the point of the kit.

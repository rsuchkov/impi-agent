# Configuration

The engine is configured from the environment / `.env` via pydantic-settings
(`crucible.config.Settings`, extended by `impi.config.ImpiSettings`). Copy
`.env.example` to `.env` and fill it in. A field's env var is its name upper-cased
(`mattermost_url` → `MATTERMOST_URL`). The real `.env` is git-ignored — never
commit secrets.

## LLM endpoint (optional)

Only needed when the runtime is to use a key rather than a sign-in: `pi`
talking to a custom OpenAI-compatible endpoint, a `claude` agent running on
an Anthropic key (the adapter reads `LLM_API_KEY` as `ANTHROPIC_API_KEY` and
`LLM_BASE_URL` as `ANTHROPIC_BASE_URL`), a `codex` agent on an OpenAI key
(`OPENAI_API_KEY`, `OPENAI_BASE_URL`), or an `antigravity` agent on a Gemini
key (`GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`). Empty when the runtime uses a
subscription login (`impi login` for pi, `impi runtime login <agent>` for a
`claude`, `codex` or `antigravity` agent) — a key set here reaches every such agent. On
`claude` and `antigravity` it wins over the agent's sign-in; on `codex` the sign-in wins and the
key is never used, which the start-up report warns about. So a deployment
whose pi agents need a key and whose other agents sign in names the key per
agent (`AGENTS_LLM_API_KEY__<AGENT>`) instead. These are forwarded into the runtime's subprocess env, not consumed
by Python.

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL` | `""` | OpenAI-compatible base URL |
| `LLM_API_KEY` | `""` | API key |
| `LLM_MODEL` | `""` | model name for the endpoint |
| `LLM_VERIFY_SSL` | `true` | set `false` to skip TLS verification |
| `AGENTS_LLM_BASE_URL__<AGENT>`, `AGENTS_LLM_API_KEY__<AGENT>`, `AGENTS_LLM_MODEL__<AGENT>` | unset | that agent's endpoint, key and model in place of the three above, in its processes' environment alone (`<AGENT>` upper-cased, `-` → `_`, as for every `AGENTS_*__<AGENT>` key) — a key for a model one agent answers with is never in another agent's environment, the engine's own agent excepted; the OAuth login (`auth.json`) stays shared |

## Provider / model defaults

Used when an agent's `agent.yaml` omits `provider`/`model`. Empty = pass no flag,
letting `pi` use its own default. A provider needs a model: `pi` refuses a
provider without one, so the engine does not start with `DEFAULT_PROVIDER`
set and `DEFAULT_MODEL` empty (nor with `SUPPORT_PROVIDER` and neither model,
nor with an `agent.yaml` naming a provider and no model anywhere). A model
alone is fine — `pi` finds its provider. See [runtime-notes.md](runtime-notes.md)
for the full resolution order.

| Variable | Default | Purpose |
|---|---|---|
| `DEFAULT_PROVIDER` | `""` | `pi` backend for agents that don't set one (e.g. `openai-codex`). Applies to agents on the deployment's default runtime (`DEFAULT_RUNTIME`); an agent on another runtime is left to that runtime's own default |
| `DEFAULT_MODEL` | `""` | model within that backend; required when `DEFAULT_PROVIDER` is set. The same rule: the default runtime's agents alone |
| `DEFAULT_FALLBACK_MODELS` | `""` | CSV of `provider/model` every agent on the default runtime (`DEFAULT_RUNTIME`) moves on to, in order, when its own model fails the way a service fails (overloaded, rate-limited/429, 5xx, unreachable) or answers with a text `runtime.fallback_on` names (by default LiteLLM's `There are no healthy deployments`; [creating-agents.md](creating-agents.md)) — not on a spent quota or a refused key. An agent's `runtime.fallback_models` replaces it; the agent's own model in the list is skipped |
| `AGENTS_FALLBACK_MODELS__<AGENT>` | — | that agent's fallback models, overriding its profile and the default; set and empty = none |
| `SUPPORT_PROVIDER` | `""` | override for the bundled `support` agent (falls back to `DEFAULT_PROVIDER`) |
| `SUPPORT_MODEL` | `""` | same, for the model (falls back to `DEFAULT_MODEL`); one of the two is required when `SUPPORT_PROVIDER` is set |

## Mattermost gateway

| Variable | Default | Purpose |
|---|---|---|
| `MATTERMOST_URL` | `http://localhost:8065` | server URL |
| `MATTERMOST_TOKEN` | `""` | bot token for the default agent (`AGENT_NAME`) |
| `MM_MAX_POST_CHARS` | `16000` | reply chunking threshold; on Slack only for what goes as text — a notice, or a reply whose blocks could not be built or were refused (blocks are cut at Slack's own limits) |
| `DM_REPLIES` | `top` | where a top-level direct message is answered, `top` or `thread` — the same setting as in the Slack table below; both chat gateways honour it (`AGENTS_DM_REPLIES__<AGENT>` per agent) |

## Slack gateway (Socket Mode)

Used by agents with `GATEWAY=slack`. Interactivity arrives over the socket, so no
HTTP receiver is needed.

**Event subscriptions.** The gateway listens for `message` and `app_mention`.
A direct message comes as `message.im`; a mention in a channel comes as
`app_mention` (the bot scope `app_mentions:read`), so an app that is to
answer mentions alone subscribes to that and not to `message.channels`/`message.groups` — with those, every message of
every channel the bot is in reaches the engine, and all but the mentions are
dropped there. An app subscribed to both sees a mention twice, under one ts;
the gateway takes it once. `app_mention` is about what reaches the engine, not
about reading: replaying a thread before the turn still needs
`channels:history` (and `groups:history` for private channels). The turn
reads the thread its message is in and nothing else — the channel and the
thread come from the event, never from the text — and a mention posted by a
workflow or another app is a bot's and is not answered. A whisper to the
person — a tool's card, a sign-in notice — goes into the thread only once the
thread has a reply: Slack shows an ephemeral message in a thread only then,
so under a message nobody has answered yet it goes beside the message, at
the top of the channel (telling needs the conversation's history scope,
`channels:history`/`groups:history`; without it the whisper goes into the
thread as before). The agent session's status and its Stop button
(`SLACK_AGENT_SESSIONS`) are set in a direct message only: in a channel's
thread they would be everyone's who reads it.

| Variable | Default | Purpose |
|---|---|---|
| `SLACK_BOT_TOKEN` | `""` | `xoxb-…` bot token for the default agent |
| `SLACK_APP_TOKEN` | `""` | `xapp-…` app-level token (scope `connections:write`) |
| `SLACK_AGENT_SESSIONS` | `false` | the Slack bot is an agent in Slack's Agents panel (the app has `agent_view`): a turn marks its session `processing` — the working indicator and Slack's Stop button — `suspended` while a tool's confirmation card waits on the person, `processing` again when answered, and `active` after. A session is a thread: the one the turn answers in, or, with `DM_REPLIES=top`, the one Slack opens under the person's message for the status alone (an empty thread beside the answer). Per agent: `AGENTS_SLACK_AGENT_SESSIONS__<AGENT>`. See [creating-agents.md](creating-agents.md) |
| `DM_REPLIES` | `top` | where a top-level direct message is answered, on Mattermost and Slack alike: `top` — at the top of the DM; `thread` — in a thread under the person's message (where a Slack agent session lives). The conversation is the DM either way, memory and all, a reply typed inside such a thread included. It places the answer to a person's message and everything the turn posts with it — a tool's confirmation card, a question with buttons, a form's button, a file; a screen, a card redrawn between turns and a scheduled turn in that DM still post at its top. Per agent: `AGENTS_DM_REPLIES__<AGENT>` |
| `SLACK_COMMAND_PREFIX` | `crux_` | message shortcuts whose callback id starts with this are commands; the rest of the id is the command name (empty = every shortcut is one). See [commands.md](commands.md) |

## Reactions as commands

On Mattermost and Slack alike, an emoji a person puts on a message can run a
command in that message's conversation, as a slash command or a shortcut would
([commands.md](commands.md#reactions-as-commands)). Needs
`INTEGRATIONS_ENABLED=true`; on Slack also the `reactions:read` scope and the
`reaction_added` event subscription.

| Variable | Default | Purpose |
|---|---|---|
| `REACTION_COMMANDS` | `""` | the **default agent's** emoji → command map: CSV of `emoji=command` or a bare `emoji` (the command is then the emoji's name); platform short names without colons. Every other agent's map is `AGENTS_REACTION_COMMANDS__<AGENT>` — per agent, because every agent in a channel sees every reaction there. An entry that is not `emoji=command` stops the engine at start, naming the key. Empty = reactions are not commands |
| `REACTION_QUOTE_LIMIT` | `1500` | how much of the reacted message the agent is shown, quoted as its author's words |
| `STOP_COMMAND` | `stop` | the command word that stops the agent's turn in flight (`/stop`, or a reaction mapped to it) — the engine's on Mattermost and Slack alike; without the slash (a leading `/` is dropped); a word that is not lowercase letters, digits, `_` or `-` stops the engine at start; empty = no such command (the ws `cancel` frame and http `/cancel` stop a turn regardless). See [commands.md](commands.md) |

## Gateway selection

| Variable | Default | Purpose |
|---|---|---|
| `GATEWAY` | `mattermost` | the gateways agents are reached through (`mattermost` \| `slack` \| `ws` \| `http`), as a CSV when several; override per agent with `AGENTS_GATEWAY__<AGENT>`. The library's fifth kind, `mcp` ([mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)), `impi` does not run: an agent put on it is skipped with a word in the log |
| `JOIN_RUNNING_TURNS` | `false` | a person's message into a conversation whose turn is running joins that turn, on every gateway (`http` included) — read by the model before its next call, answered in it — instead of waiting for the next turn (chat) or being refused with 409 (`http`); one the turn ends without reading runs next ([http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md)) |
| `CHANNEL_CONVERSATION_PER_AUTHOR` | `false` | a channel, or a thread in one, is a conversation of its own per person who speaks to the agent there (`AuthorKey`, on every gateway — a ws frame of kind `thread`/`channel` with a `user_id` too): their session and memory, the thread's replies as context either way; the answer still goes in the thread. The turn is then the author's own, and a tool that acts as the person — a connection tool, an MCP server's tool with `${connection:…}` — acts there as it does in a direct message ([security.md](security.md)) |

Gateway kinds mix freely in one engine process — agent A on Slack, agent B on
Mattermost, agent C on ws, each with its own connection, supervised
independently. One constraint: all Mattermost agents share the single
`MATTERMOST_URL` (one MM server per process).

**One agent, several gateways.** `AGENTS_GATEWAY__ASSISTANT=mattermost,slack`
reaches the same agent through both: one profile, one runtime session per
conversation, a reply through the gateway the message came in by. The first
in the list is the agent's **default gateway** — where a turn the engine
starts by itself (a scheduled task, a reported event) goes, when the
conversation is live there (or nowhere yet); otherwise it goes where the
conversation last spoke. A tool's confirmation card is posted in every
gateway the conversation is live in; the first answer, from whichever copy,
settles it and every copy shows the verdict. A gateway whose tokens are
missing is left out with a logged reason; the agent runs on the rest. What a tool call may do is
decided per call by the gateway the conversation is in: a channel-admin tool
asked for from Slack, which has no channel administration, is refused with
`not available through this gateway` even though the agent has the tool
through Mattermost. Which conversation a Slack thread and an http dialog are
the same one is the application's to say (`ConversationKey`); `impi` keeps the
platform's own ids, so a conversation stays within its gateway — per person in
a channel or a thread with `CHANNEL_CONVERSATION_PER_AUTHOR`.

## ws gateway (custom client services)

A duplex WebSocket hub for your own programs — see
[ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md). Started only when some agent has
`AGENTS_GATEWAY__<AGENT>=ws`.

| Variable | Default | Purpose |
|---|---|---|
| `WS_HOST` | `0.0.0.0` | hub bind host |
| `WS_PORT` | `8424` | hub port (`ws://host:port/ws`) |

Client services are dynamic keys (register with `impi ws add-service`):
`WS_SERVICE_TOKEN__<NAME>` — the service's bearer token;
`WS_SERVICE_AGENTS__<NAME>` — CSV allowlist of agents it may address
(unset = every ws agent);
`WS_SERVICE_DELTAS__<NAME>` — CSV of `text`, `thoughts`: the deltas the
service may be granted when it speaks protocol 2 (the answer as the model
writes it, the model's reasoning); unset or empty = none, another word stops
the engine at start;
`WS_SERVICE_TOOL_OUTPUT__<NAME>` — `true` lets the service be granted what
the runtime's built-in tools did (`tool_output` frames, when it speaks
protocol 2 and asks: the text a built-in returned, a command's output, a
change to a file — never an engine tool's result); unset = no, a value that
is not a boolean stops the engine at start (`WS_SERVICE_TOOL_OUTPUT__<NAME>:
'<value>' is not a boolean (true/false)`);
`WS_SERVICE_ROOTS__<NAME>` — the folders a message of the service may name
as the agent's working folder (`cwd`), absolute paths separated by `:` (`;`
on Windows); unset = it may name none, a relative path stops the engine at
start. The last three are read only for a service with a token, and only when
the hub is built (some agent runs on `ws`) — so only then does a bad value
stop the engine.

## http gateway (request/turn API)

A request/turn HTTP API for programs that cannot hold a socket open — a browser
behind someone else's server, a caller spread over several nodes; see
[http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md). Started when some agent has
`AGENTS_GATEWAY__<AGENT>=http`, or the engine is a replica (below).

| Variable | Default | Purpose |
|---|---|---|
| `HTTP_HOST` | `0.0.0.0` | hub bind host |
| `HTTP_PORT` | `8428` | hub port (`http://host:port/v1`) |
| `HTTP_MAX_WAIT_S` | `8` | the longest a poll may wait for new events, whatever the caller asks — every waiting poll holds a connection |
| `HTTP_DRAIN_S` | `20` | on shutdown, how long the hub lets its running turns finish after it stopped taking new messages; keep the orchestrator's grace period above it |

Callers are dynamic keys (register with `impi http add-caller`):
`HTTP_CALLER_TOKEN__<NAME>` — the program's bearer token;
`HTTP_CALLER_AGENTS__<NAME>` — CSV allowlist of agents it may address
(unset = every http agent);
`HTTP_CALLER_ROOTS__<NAME>` — the folders a turn's body may name as the
agent's working folder (`cwd`), as for a ws service; read, and a relative
path stops the engine at start, only when the http hub is built (some agent
runs on `http`). The program is trusted to say who its user is
(`X-User-Id`, `X-Username`); a deployment that needs the caller to prove it
writes its own authenticator on the library.

## Several engine processes (replicas)

Two or more engines on one store — pods behind a balancer. Each process is a
replica with an address the others reach it at, and all share one secret for
what they hand each other over the http hub's port: a turn for a conversation
another replica owns (the one whose runtime remembers it), a click on a card
another replica posted, and the question whether a person may answer a card
another replica asked, before it is shown. The hub runs for these routes even
with no http agent.
Both set = conversations have owners and are forwarded; either empty = one
process, nothing is forwarded (two replicas then each serve whatever reaches
them, and a card can be answered only where it was posted).

| Variable | Default | Purpose |
|---|---|---|
| `REPLICA_URL` | `""` | this process's address on the hub's port, as the other replicas reach it (`http://10.0.3.7:8428`; in Kubernetes the pod IP from the downward API) |
| `REPLICA_TOKEN` | `""` | the secret every replica presents on the internal routes; one value for the whole deployment |

The replicas share one configuration apart from `REPLICA_URL`: the same
`INTEGRATIONS_SECRET` and `INTEGRATIONS_PUBLIC_URL` above all, since a card one
replica posts is clicked through whichever replica the callback address reaches,
and that replica answers 403 to a secret that is not its own. A deployment that
mounts one `.env` on every pod has this by construction.

A message through a gateway whose connection one replica holds (Mattermost,
Slack) is forwarded to the owner; one through the http or ws gateway is served
where it arrived — a balancer pinned the caller there, a socket is open there —
and the conversation moves with it, the owner's older memory caught up from the
application's history on the next turn.

## Agents

| Variable | Default | Purpose |
|---|---|---|
| `AGENTS_PATH` | `""` | directory holding `agents/<name>/agent.yaml` + `.pi/`. A plain directory (may be a git repo, but nothing requires it). A relative path is taken from where the engine starts. |
| `AGENTS_ENABLED` | `""` | CSV of agent names to run; empty = all found in `AGENTS_PATH` |
| `SKILLS_COMMAND` | `skills` | trigger word of the library browser: the platform's slash command must use this exact word, or it goes to an agent instead |
| `SKILLS_PATH` | `""` | the shared skill library (its own directory, ideally its own git repo); empty = `_skills` beside the agents. See [skills.md](skills.md) |
| `AGENT_NAME` | `assistant` | the default agent: the one `MATTERMOST_TOKEN`/`SLACK_*`/`COMMAND_TOKENS` fall back to, and the one `/command/default` resolves to when several agents run |
| `COMMAND_TOKENS` | `""` | slash-command tokens of the default agent (CSV); the per-agent key wins where both are set |
| `DOTENV_PATH` | `.env` | file the per-agent keys below are read from |
| `HISTORY_MAX_CHARS` | `24000` | the earlier messages replayed into a prompt, all together, newest first; the first one past what is left is cut to fit with a mark (when at least 200 characters of it fit), older ones are left out |
| `HISTORY_MESSAGE_MAX_CHARS` | `8000` | one replayed message; past it the message is cut with a mark saying how much is not shown — and `read_message("<id>")` when the turn may call that tool and the message is the platform's |

`AGENT_NAME` answers the same question at two scopes, so be clear which one you
are reading. Set **here**, it names the deployment's default agent. Inside the
environment of an agent's **own process** the engine overwrites it with that
agent's name, so a program the agent runs can tell who it is running as — which
is how `secret-exec` finds the right identity. A program run by hand in the
engine's container sees the deployment value, not an agent's.

### Per-agent keys (dynamic)

These are keyed by the upper-cased agent name (`-`→`_`) and read from the
environment or `.env`. They are dynamic (not fixed fields), so they don't appear
as defaults — set only the ones you need.

| Pattern | Purpose |
|---|---|
| `AGENTS_MM_TOKEN__<AGENT>` | that agent's Mattermost bot token |
| `AGENTS_SLACK_BOT_TOKEN__<AGENT>` | that agent's Slack bot token |
| `AGENTS_SLACK_APP_TOKEN__<AGENT>` | that agent's Slack app-level token |
| `AGENTS_SLACK_AGENT_SESSIONS__<AGENT>` | whether that agent's Slack bot is an agent in Slack's panel (`SLACK_AGENT_SESSIONS` for the rest) |
| `AGENTS_DM_REPLIES__<AGENT>` | where that agent answers a top-level direct message, `top` or `thread` (`DM_REPLIES` for the rest) |
| `AGENTS_GATEWAY__<AGENT>` | that agent's gateway (`mattermost` \| `slack` \| `ws` \| `http`), or several as a CSV (`mattermost,slack`); the first is its default; `mcp` is skipped, as under `GATEWAY` |
| `AGENTS_SKILLS__<AGENT>` | override that agent's skills (CSV of names; empty = none; unset = its `agent.yaml`) |
| `AGENTS_ENV__<AGENT>` | override the engine environment variables that agent's process inherits (CSV of names, `*` allowed; empty = none beyond the base set; unset = its `agent.yaml` `runtime.env`) |
| `AGENTS_FALLBACK_MODELS__<AGENT>` | override that agent's fallback models (CSV of `provider/model`; empty = none; unset = its `agent.yaml`, else `DEFAULT_FALLBACK_MODELS`) |
| `AGENTS_REACTION_COMMANDS__<AGENT>` | that agent's emoji → command map (CSV of `emoji=command`); the default agent falls back to `REACTION_COMMANDS`, every other agent to none |

An agent is present only if its token is set; a tokenless profile is skipped.

## State

| Variable | Default | Purpose |
|---|---|---|
| `DATA_DIR` | `data` | base dir for the inventory file, `pi` session dirs, logs |
| `STORE_BACKEND` | `sqlite` | what kind of database holds the inventory: `sqlite` (a file), `sql` (PostgreSQL or MySQL, the same tables on a server) or `mongo` — see [storage.md](storage.md) |
| `DB_NAME` | `""` | which one: a file path on `sqlite` (default `{DATA_DIR}/impi.db`), a database name on `mongo` (default `impi`); unused on `sql`, whose URL names its database |
| `DB_URL` | `""` | where the server is: required on `sql` (`postgresql+asyncpg://…/<database>`, `mysql+asyncmy://…/<database>`) and `mongo`, unused on `sqlite`. Connection options (replica set, TLS, credentials) go in this URL |
| `DB_COLLECTION_PREFIX` | `""` | on `mongo`, a prefix for every collection name, for a database shared with another engine or an application; letters, digits, `_` and `-`. Unused on `sqlite`, refused on `sql` (a database or schema of its own instead) |

`DB_PATH` is the name `DB_NAME` had when SQLite was the only option and still
works, so a deployment that set it keeps opening the same file.
| `DOTENV_PATH` | `.env` | where the `.env` file itself lives — containers mount the config directory and point this at `/app/conf/.env` |

## Files and photos

See [files.md](files.md) for what an agent gets and what each platform needs.

| Variable | Default | Purpose |
|---|---|---|
| `ATTACHMENTS_ENABLED` | `true` | master switch: off = attachments are ignored |
| `ATTACHMENTS_DIR` | `""` | where attachments land; default `{DATA_DIR}/attachments` |
| `SHARED_DIRS_ROOT` | `""` | where the directories agents share live (`runtime.shared_dirs`, one per name under it, writable to every agent naming it); default `{DATA_DIR}/shared`. With agent containers, the `impi-shared` volume at `/app/shared` |
| `ATTACHMENT_MAX_MB` | `20` | per-file cap; a bigger file is skipped, the message still arrives |
| `ATTACHMENT_CONVERSATION_MAX_MB` | `200` | what one conversation may hold in all, the agent's own files counted; past it the oldest files make room; `0` = no cap; must be at least `ATTACHMENT_MAX_MB` |
| `ATTACHMENT_RETENTION_DAYS` | `14` | days since a conversation's last activity after which its files go — people's, the agent's and the record of what arrived ([files.md](files.md)); `0` = keep forever |
| `INLINE_IMAGE_MAX_MEGAPIXELS` | `40` | what a picture shown to the model may unpack to, read from its header; above it, or with a header that does not say, the picture is held back and its `[attached]` line says why |
| `INLINE_IMAGE_MAX_MB` | `4` | above this a picture is not shown to the model, only named by path |

## Scheduled work

See [tasks.md](tasks.md) for what a task is and how a missed run is handled.

| Variable | Default | Purpose |
|---|---|---|
| `SCHEDULER_ENABLED` | `true` | master switch: off = no ticker, and no agent is offered the scheduling tools |
| `SCHEDULER_TICK_S` | `20` | the longest the ticker waits between passes; it wakes sooner for work falling due sooner (see [tasks.md](tasks.md)) |
| `SCHEDULER_TIMEZONE` | `UTC` | the zone a task's schedule is read in when it names none (the container runs in UTC) |
| `SCHEDULER_MAX_CONCURRENT` | `2` | scheduled runs at once; the runtime allows `RUNTIME_MAX_CONCURRENT_SESSIONS` in total |
| `SCHEDULER_RUN_DEADLINE_S` | `900` | stop waiting on a run (the turn is not cancelled) |
| `SCHEDULER_STARTUP_GRACE_S` | `60` | wait this long after a start before catching anything up |
| `SCHEDULER_MAX_FAILURES` | `5` | failures in a row before a task is paused |
| `SCHEDULER_MAX_TASKS_PER_AGENT` | `50` | cap on tasks one agent may create |
| `SCHEDULER_MAX_TASKS_PER_CONVERSATION` | `20` | cap on tasks one conversation may hold |
| `SCHEDULER_DRAIN_S` | `0` | at shutdown, how long a run in flight may finish before it is cancelled |
| `SCHEDULER_TASK_RETENTION_DAYS` | `30` | how long a finished task stays listed before it goes with its runs |
| `TASKS_COMMAND` | `tasks` | the slash command the task browser binds to |

## Runtimes

An agent runs on the runtime its `agent.yaml` names (`runtime.kind`), or on
the deployment's default. Four are here: `pi`; `claude` — Claude Code
through its ACP adapter ([runtime-notes.md](runtime-notes.md#claude-code-acp));
`codex` — OpenAI's Codex through its ACP adapter
([runtime-notes.md](runtime-notes.md#codex-acp)); and `antigravity` — Google's
Antigravity CLI ([runtime-notes.md](runtime-notes.md#antigravity-acp)).

| Variable | Default | Purpose |
|---|---|---|
| `DEFAULT_RUNTIME` | `pi` | the runtime for an agent whose `agent.yaml` names none: `pi`, `claude`, `codex` or `antigravity`; a profile `impi agent add` or `create_agent` writes without a runtime starts with this runtime's scaffold. `DEFAULT_PROVIDER`/`DEFAULT_MODEL` apply to agents on this runtime alone |
| `PI_BIN` | `pi` | path to the `pi` CLI (assumed on `PATH`) |
| `CLAUDE_ACP_BIN` | `claude-agent-acp` | path to the Claude Code ACP adapter, the program a `claude` agent runs on (assumed on `PATH`; the engine image ships it). A `claude` agent signs in with `impi runtime login <agent>` or runs on `LLM_API_KEY` |
| `CODEX_ACP_BIN` | `codex-acp` | path to the Codex ACP adapter, the program a `codex` agent runs on (assumed on `PATH`; the engine image ships it, with the Codex CLI beside it). A `codex` agent signs in with `impi runtime login <agent>` (a ChatGPT account) or runs on `LLM_API_KEY` — not both: with both, Codex uses the sign-in |
| `ANTIGRAVITY_BIN` | `agy` | path to Google's Antigravity CLI, the program an `antigravity` agent runs on (assumed on `PATH`; the engine image has it only when built with `WITH_ANTIGRAVITY=1`, a line of `compose.env`). An `antigravity` agent signs in with `impi runtime login <agent>` (a Google account, for an agent that answers its owner alone) or runs on `LLM_API_KEY`, a Gemini API key; with both, the key is used |
| `RUNTIME_CONFINEMENT` | `conversation` | how far an agent's runtime process is confined with Landlock: `conversation`, `agent` or `off`. A confined process reads its profile and the skill library and writes only its own files, memory, the directories it shares (`runtime.shared_dirs`) and scratch space (`TMPDIR`, `HOME`; on `antigravity` `HOME` is the agent's own home); everything else — the engine's configuration, other agents, other processes' environments — is out of its reach. At `conversation` "its own" is one conversation's: a process sees neither another conversation's memory and attachments nor its process. At `agent` an agent's conversations share them. A `claude` or `codex` agent's conversations share its home — every transcript and the sign-in — at every level: for it the boundary is the agent ([security.md](security.md#the-agents-process-and-the-engine)). At `conversation` a conversation's scratch space is cleared a day after its last process ended, and a scheduled run's when its process ends. Per agent: `runtime.confinement` in `agent.yaml` or `AGENTS_CONFINEMENT__<AGENT>`. The bundled `support` agent is `off` by default. A kernel without Landlock runs every process unconfined, with a warning at startup. `RUNTIME_CONFINEMENT_MECHANISM` says what holds a process to its level: under `gvisor` the same paths are what its sandbox is given, and a process that cannot be sandboxed is not started. |
| `AGENTS_CONFINEMENT__<AGENT>` | — | that agent's confinement level, overriding its profile |
| `RUNTIME_NETWORK_PORTS` | `443,80` | the TCP ports a confined process may connect to, at any address (CSV): the model's API and the web. The engine adds the ports of the services the process is pointed at by a URL in its environment — the tool server, the browser (`BROWSER_CDP_URL`), the secret broker (`SECRET_BROKER_URL`), a proxy (`HTTPS_PROXY`) — and a profile adds its own with `runtime.network_ports`. Every other TCP port is refused, and binding one always is — a process has nothing to listen for. UDP, and so DNS, is not touched. Empty = the network is not restricted. Needs Landlock ABI 4 (Linux 6.7); an older Landlock confines the files and leaves the network, and the startup log says so. Under the gVisor mechanism this list means something else: the internet is open on every port, and these — with the services the process is pointed at by a loopback URL and the ports its profile names — are the ports of this machine's loopback carried into its sandbox; empty carries none of its own ([gvisor.md](gvisor.md#the-network)). |
| `RUNTIME_CONFINEMENT_MECHANISM` | `landlock` | what holds a confined process to its level: `landlock` (rules of this machine's kernel on the process) or `gvisor` (a sandbox with a kernel of its own around each process, started with `runsc`). The level, `RUNTIME_CONFINEMENT`, means the same under both. `gvisor` is never fallen back from — where no sandbox starts, a confined agent's process does not start and the confinement line says why — and it does not start in the compose install's containers; an agent in a container of its own stays under Landlock there. Inside a sandbox the process is root of the sandbox alone, and file and process operations are several times slower ([gvisor.md](gvisor.md)) |
| `RUNTIME_GVISOR_BIN` | `runsc` | gVisor's `runsc`, by name on `PATH` or by path, with its `gvisor-bin/` directory beside it. A release older than 20261130 is refused |
| `RUNTIME_GVISOR_PLATFORM` | `""` | how gVisor intercepts system calls: empty for its default (`systrap`), or `kvm` (needs `/dev/kvm`) |
| `RUNTIME_GVISOR_NETWORK` | `sandbox` | a sandboxed process's network. `sandbox`: a stack of its own through `passt` — the internet on every port, and of this machine only loopback ports carried in: those of the services its environment points it at by a loopback URL, `RUNTIME_NETWORK_PORTS` and the ports its profile names (`runtime.network_ports`). Needs `passt`. `host`: this machine's network as it is, unrestricted — the startup line warns |
| `RUNTIME_GVISOR_DNS` | `""` | the resolvers a sandbox on its own network is given (CSV of IPv4 addresses, none on a loopback; anything else is refused at startup); empty for this machine's, leaving out those on its loopback. Needed where every resolver the machine lists is on its loopback |
| `RUNTIME_EXTENSIONS` | `""` | which `AGENTS_PATH/_extensions/<name>/index.ts` load into every agent's runtime (CSV of directory names). Nothing loads for merely being present: the directory is writable by any agent with `write`, and an extension is code in every agent's process. The engine logs what is present but not named; `impi doctor` lists both; with agent containers, `impi agent sync` passes the names to each host |
| `RUNTIME_ENV`, `RUNTIME_ENV__<AXIS>` | `""` | names (CSV) of the engine's own environment variables every agent's process inherits beside the base set (`PATH`, `HOME`, locale, proxies, certificate bundles, `PI_*`). Each compose overlay that puts a variable into the engine's environment for the agents declares it under its own `RUNTIME_ENV__` key (`RUNTIME_ENV__BROWSER=BROWSER_CDP_URL`, `RUNTIME_ENV__SECRETS=SECRET_BROKER_*`); nothing else the engine holds reaches a process. A family is `PREFIX_*` with a literal prefix of three characters or more, and may not cover the engine's own (`AGENTS_`, `MATTERMOST_`, `SLACK_`, `TOOL_`, `INTEGRATIONS_`, `HTTP_CALLER_`, `WS_SERVICE_`, `COMMAND_TOKENS`, `DB_`, `LLM_`, `REPLICA_`, `MCP_`) — the engine refuses to start on one that does. The value must be in the engine's process environment (compose `environment:`, a `compose.d/` drop-in) — a line in `conf/.env` does not reach an agent. The bundled `support` agent inherits everything. Every process also gets `PI_OFFLINE=1`: no version check, no download of `rg`/`fd`, no install of a package `settings.json` names |
| `RUNTIME_SESSION_DIR` | `""` | where conversation memory lives; default `{DATA_DIR}/sessions` (a directory per agent, one per conversation in it). A deployment from before v0.62.0 has its `pi-sessions` moved there at startup |
| `RUNTIME_TIMEOUT` | `180` | per-turn timeout (s) when `agent.yaml` omits `runtime.timeout` |
| `RUNTIME_MAX_CONCURRENT_SESSIONS` | `4` | max concurrent runtime processes |
| `RUNTIME_MAX_SESSIONS_PER_AGENT` | `0` | a second bound, per agent; `0` = only the global one |
| `RUNTIME_SESSION_IDLE_TTL` | `1800` | reap a runtime process after this many idle seconds |
| `SESSION_RETENTION_DAYS` | `0` | forget, at startup, every conversation idle for this many days or more — its record, the runtime's files and the files it received (what `impi sessions purge-idle --days N` does by hand); `0` = never, memory is kept until deleted |
| `PROCESSED_POSTS_RETENTION_DAYS` | `7` | how long the engine remembers having answered a message (so a reconnect replaying it is not answered twice); pruned at startup; `0` = keep forever |
| `RUNTIME_EVICT_IDLE_ON_PRESSURE` | `true` | when every slot is held, drop the longest-unused idle subprocess to make room for a new turn instead of making it wait; memory is on disk, so the evicted conversation resumes on its next turn |
| `RUNTIME_ACQUIRE_TIMEOUT_S` | `120` | how long a turn waits for a free slot before giving up with "the engine is full" — reached only when every slot is busy, or eviction is off |

## Agent containers

Each agent's runtime in a container of its own — see
[agent-containers.md](agent-containers.md). Off by default; the installer asks,
and `impi agent sync` writes everything below except the first key.

| Variable | Default | Purpose |
|---|---|---|
| `AGENT_HOSTS_ENABLED` | `false` | ask each agent's own host for a runtime instead of forking one |
| `AGENT_HOST_URL` | `http://agent-{agent}:8428` | where a host is; `{agent}` is the name |
| `AGENT_HOST_TIMEOUT` | `30` | seconds to wait for a host to accept and answer a spawn |
| `AGENTS_HOST_TOKEN__<AGENT>` | — | the secret that agent's host shares with the engine |
| `AGENTS_HOST_URL__<AGENT>` | — | override the address for one agent |

An agent with no `AGENTS_HOST_TOKEN__…` runs in the engine, whatever the URL
would be — a host that would accept anybody is not one the engine will talk to.
The engine names such agents in its log at boot.

Note the deployment-level key `IMPI_AGENT_CONTAINERS` in `~/.impi/compose.env`,
which is separate: it decides whether the generated overlay is merged at all.

## Tool server

| Variable | Default | Purpose |
|---|---|---|
| `TOOL_ENABLED` | `true` | master switch for the typed-tool server |
| `TOOL_SERVER_HOST` | `127.0.0.1` | tool-server bind host |
| `TOOL_SERVER_PORT` | `8422` | tool-server port |
| `TOOL_PUBLIC_URL` | `""` | what agents should CALL, when that is not where it binds (set with agent containers) |
| `MODEL_PROXY_ENABLED` | `false` | the model proxy on the tool server: a conversation entitled to a model on a person's connected account calls it through the engine, which signs the call with the account ([connections.md](connections.md) "A model on the person's account"); off, such a model is refused. Needs a connections provider (`CONNECTION_*`): the engine refuses to start otherwise, and only warns when no `MODEL_PROXY_URL__<PROVIDER>` is set |
| `MODEL_PROXY_URL__<PROVIDER>`, `MODEL_PROXY_AUTH__<PROVIDER>` | unset | per connections provider: the base URL the model's request path is appended to, and how the token is presented — `bearer` (default) or the header it goes in (`x-api-key`) |

Individual tools read their own settings from `TOOL_<TOOL>_*` keys (loaded by the
registry, not declared centrally), e.g. `TOOL_CREATE_CHANNEL_OWNER_USERNAME` — the
human owner auto-added to private channels an agent creates.

### Programs (`run_python`)

The limits of a program an agent writes ([creating-agents.md](creating-agents.md)
"Programs over many records"):

| Variable | Default | Purpose |
|---|---|---|
| `TOOL_RUN_PYTHON_MAX_CALLS` | `300` | tool calls one program may make |
| `TOOL_RUN_PYTHON_PARALLEL_CALLS` | `8` | of them at once |
| `TOOL_RUN_PYTHON_TIMEOUT_S` | `120` | the whole program, its calls' waits included; its worker is stopped past it |
| `TOOL_RUN_PYTHON_MEMORY_MB` | `256` | the interpreter's heap |
| `TOOL_RUN_PYTHON_RESULT_MAX_CHARS` | `16000` | what the model is handed, and of what the program printed; a longer result is handed over cut — stashed in the conversation with its id where attachments are on (`ATTACHMENTS_ENABLED`) |
| `TOOL_RUN_PYTHON_CODE_MAX_CHARS` | `64000` | the program's source |
| `TOOL_RUN_PYTHON_WORKERS` | `4` | programs running at once across the engine (a worker process each) |
| `TOOL_RUN_PYTHON_CALL_ARGS_MAX_KB` | `256` | the arguments of one call a program makes, as JSON; checked before the call waits for its turn, so a program gathering many large calls holds no copies of them meanwhile |
| `TOOL_RUN_PYTHON_STASH_MAX_KB` | `1024` | one value a program keeps with `stash()`, as JSON |
| `TOOL_RUN_PYTHON_TYPE_CHECK` | `false` | check a program's types before it runs; off, a wrong type stops it as it runs |

Each number must be positive: one that is not stops the engine as its settings load.

### Agent provisioning (`create_agent` tool + `impi agent add`)

| Variable | Default | Purpose |
|---|---|---|
| `TOOL_CREATE_AGENT_ADMIN_TOKEN` | `""` | Mattermost **system-admin** PAT; enables automatic bot creation (the support agent's `create_agent` tool and the `impi agent add` CLI) |
| `TOOL_CREATE_AGENT_TEAM` | `""` | team new bots join; empty = the server's first team |
| `TOOL_CREATE_AGENT_MATTERMOST_URL` | `""` | override; falls back to `MATTERMOST_URL` |
| `TOOL_CREATE_AGENT_AGENTS_PATH` | `""` | override; falls back to `AGENTS_PATH` |
| `TOOL_CREATE_AGENT_DOTENV_PATH` | `""` | override; falls back to `DOTENV_PATH` |
| `TOOL_CREATE_AGENT_DEFAULT_RUNTIME` | `""` | override; falls back to `DEFAULT_RUNTIME` — which runtime's scaffold a profile created without a runtime starts with |

## Connected accounts

People's own accounts at an OAuth provider, used by tools acting as them — see
[connections.md](connections.md). Off until a provider is configured; then
`CONNECTIONS_KEYS` and `CONNECTIONS_PUBLIC_URL` are required, and the engine
does not start without them. Agents on the ws and http gateways are offered no
connected account whatever these say: their user ids are the calling
program's word. Neither family may be handed to an agent by a pattern in
`runtime.env`, `AGENTS_ENV__*` or `RUNTIME_ENV*`.

| Variable | Default | Purpose |
|---|---|---|
| `CONNECTIONS_KEYS` | `""` | Fernet keys, CSV: the first seals, every one opens. `impi connections key` puts a new one first |
| `CONNECTIONS_PUBLIC_URL` | `""` | where a person's browser reaches the callback listener; each provider is given `<this>/oauth/callback` as its redirect URI, and a credential provider's form is `<this>/connect/<link>`. Use `https://` |
| `CONNECTIONS_HOST` | `0.0.0.0` | callback listener bind host |
| `CONNECTIONS_PORT` | `8429` | callback listener port — its own, serving `GET /oauth/callback` and the credential form at `/connect/<link>`, nothing else |
| `CONNECTIONS_COMMAND` | `connections` | the command that opens the panel (a direct message only) |

### Per-provider keys (dynamic)

One family per field, the provider's name last; the name is the suffix
lower-cased, `_` read as `-` (`__SELF_HOSTED` is `self-hosted`). Environment
over `.env`, like every other key.

| Key | Default | Purpose |
|---|---|---|
| `CONNECTION_CLIENT_ID__<NAME>` | — | the OAuth application's ID; its presence configures an OAuth provider |
| `CONNECTION_CLIENT_SECRET__<NAME>` | — | required for an OAuth provider |
| `CONNECTION_KIND__<NAME>` | `gitlab` | `gitlab`, `oauth2`, or `credential` — a system with no OAuth, where the person enters a credential they made themselves (a personal token, an API key); `credential` names the provider by itself, with no client |
| `CONNECTION_WHOAMI_URL__<NAME>` | — | `credential`: where the system says whose a credential is (required) |
| `CONNECTION_CREDENTIAL_AUTH__<NAME>` | `bearer` | `credential`: how it is carried to the system — `bearer`, or `basic` (the credential as the user name, `token` as the password) |
| `CONNECTION_CREDENTIAL_HINT__<NAME>` | `""` | `credential`: where one comes from, shown on the form |
| `CONNECTION_BASE_URL__<NAME>` | — | GitLab's address; required for `gitlab` |
| `CONNECTION_AUTHORIZE_URL__<NAME>`, `CONNECTION_TOKEN_URL__<NAME>`, `CONNECTION_USERINFO_URL__<NAME>` | — | required for `oauth2` |
| `CONNECTION_REVOKE_URL__<NAME>` | `""` | `oauth2`: RFC 7009 revocation, when the provider has it |
| `CONNECTION_SCOPE__<NAME>` | gitlab: `read_api` | scopes asked for at consent |
| `CONNECTION_API_URL__<NAME>` | gitlab: `<base>/api/v4` | where the tools call; a path never leaves it; required for `oauth2` and `credential` |
| `CONNECTION_MATCH_EMAIL__<NAME>` | `true` | the account's email must be the chat profile's |
| `CONNECTION_AGENTS__<NAME>` | unset = every agent | CSV of agents that may use it; empty = none |
| `CONNECTION_ACCOUNT_EXTRA__<NAME>` | `""` | CSV of fields of the provider's userinfo answer kept beside the account's id, username, name and email (`groups`, say), as the provider sends them; the application's account rule and owner rule see them as `account.extra` (impi's own rule reads the email only); `connected_accounts` does not list them. As of the connect: a reconnect refreshes them |

## MCP servers

Declared as files under `$AGENTS_PATH/_mcp/` (`impi mcp add`, see
[mcp.md](mcp.md)), not as settings. Their secrets are: a `${NAME}` in a
server's headers or environment is read when the server is connected from the
engine's process environment or from `conf/.env`, like every other secret; only
the `MCP_` family may be named (`MCP_GITHUB_TOKEN`), and it is the engine's
own, never reaching an agent's process. `${connection:<provider>}` in a header is the token of the person
whose turn it is ([connections.md](connections.md)).

| Variable | Default | Purpose |
|---|---|---|
| `MCP_RECHECK_S` | `300` | how often (s) every server's tools are compared with its snapshot again; `0` = only on `impi reload` and when a server says they changed. A `list_as: person` server is not asked here: it is asked with a person's token before their turn, a listing kept five minutes (or the server's ttl, when longer) per person, and what one finds on a trusted server is pinned at once, whatever this is |
| `MCP_<ANYTHING>` | — | whatever a server entry's `${…}` names; by convention `MCP_<SERVER>_TOKEN` (the engine's own `MCP_RECHECK_S` is in the family too, and an entry naming it gets its value) |

## Interactivity (widget/form callbacks)

| Variable | Default | Purpose |
|---|---|---|
| `INTEGRATIONS_ENABLED` | `true` | master switch for widgets/forms |
| `INTEGRATIONS_HOST` | `0.0.0.0` | receiver bind host |
| `INTEGRATIONS_PORT` | `8423` | receiver port |
| `INTEGRATIONS_PUBLIC_URL` | `""` | URL a containerized Mattermost calls back to; default `http://host.containers.internal:{port}`; `auto` = detect the host LAN IP at startup |
| `INTEGRATIONS_SECRET` | minted on first start | a segment of every callback path (`<public url>/<secret>/interact`, `/dialog`, `/command/<agent>`): the receiver answers 403 off it, so only the Mattermost that was handed the URL can click, submit or run a command. At least 16 of `[A-Za-z0-9_-]`. Changing it means re-registering every slash command — see [commands.md](commands.md) |
| `INTEGRATIONS_UI_TIMEOUT` | `90` | seconds to await a human on a blocking confirm/select (and on a tool's confirmation card) before default-reject. Must stay below 270: the runtime's tool extension gives up on a call after 300 s, and an answer arriving later would run a call the model was already told had failed |
| `TOOL_TRACE_ENABLED` | `true` | the progress message while a turn runs tools (its steps so far; never results) — in the thread, or in a thread under the message the turn answered — and the http journal's record of the calls; see [tool-trace.md](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md); needs interactivity |
| `TOOL_TRACE_AFTER` | `nothing` | what becomes of the progress message when the turn ends: `nothing` — deleted, the reply stands alone; `button` — it settles into the button that opens the list of calls |
| `TOOL_TRACE_RETENTION_DAYS` | `14` | drop traces older than this at startup; `0` keeps them all |
| `USAGE_RETENTION_DAYS` | `90` | drop rows of the `usage` ledger (what turns cost, for `runtime.budget`) older than this at startup; `0` keeps them all |

Commands (slash commands) reach the same receiver at
`POST {INTEGRATIONS_PUBLIC_URL}/{INTEGRATIONS_SECRET}/command/<agent>` — register that URL with the
platform's command and put the token it issues in the dynamic key
`AGENTS_COMMAND_TOKENS__<AGENT>` (CSV, one per command). An agent with no tokens
refuses every command. `/command/default` in place of the agent's name lets the
engine pick: the only agent running, else `AGENT_NAME`; paired with the
unsuffixed `COMMAND_TOKENS`, a single-agent deployment names no agent anywhere.
Slack needs no URL — it uses `crux_*` message shortcuts over its socket. See
[commands.md](commands.md).

See [troubleshooting.md](troubleshooting.md) if callbacks don't arrive.

## Inter-agent messaging (impi)

| Variable | Default | Purpose |
|---|---|---|
| `AGENTS_REPLY_TO_AGENTS` | `true` | agents answer other agents' mentions in the chat; `delegate` does not depend on it |
| `AGENT_MAX_HOPS` | `4` | refuse an agent-triggered turn past this depth from a human |
| `AGENT_RATE_LIMIT_TURNS` | `6` | max agent-triggered turns per conversation… |
| `AGENT_RATE_WINDOW_S` | `60` | …within this sliding window (seconds) |

## Secrets

An agent asks for a credential, you approve it in chat, and the value is
injected into the process it named — never into the model's context. Full guide:
[secrets.md](secrets.md).

**None of it is configured in this file.** Secrets are a tool that ships beside
the engine rather than a part of it: the broker runs in its own container, and
its two clients — `secret-exec`, which an agent runs, and `ward-admin`, which
`impi ward …` runs — read their settings from the container's environment, which
the compose overlay declares. The engine has no field for any of this, and a
value here would reach nothing.

| Variable | Where | Purpose |
|---|---|---|
| `SECRET_BROKER_URL` | the overlay, on the engine's container | where the broker answers |
| `SECRET_BROKER_CERTS_DIR` | the same | where the identities are mounted |
| `SECRET_BROKER_CERT` / `_KEY` / `_CA` | optional | explicit paths, for a deployment that mounts them elsewhere |

An identity is otherwise derived: an agent presents `<certs>/<its own
name>.crt`, the operator presents `<certs>/operator.crt`, and both verify the
broker against `<certs>/ca.crt`. The engine's whole contribution is `AGENT_NAME`,
a generic fact it gives every agent about itself. The authority's key is in none
of these directories — it lives with the broker, so nothing on this side can mint
an identity for an agent that does not exist.

The broker's own settings — the store's address, the approvers, the timeouts —
are `WARD_*` and live in its container's environment, not here.

| Variable | Default | Purpose |
|---|---|---|
| `WARD_VAULT_ADDR` | `http://127.0.0.1:8200` | the store, on the loopback it shares with the broker |
| `WARD_ROLE_ID` | — | the broker's AppRole; written by `ward init` |
| `WARD_UNSEAL_KEY_FILE` / `WARD_SECRET_ID_FILE` | — | unattended unlock, mounted as files; the broker waits up to two minutes for the store before using them |
| `WARD_GATEWAY` | `mattermost` | which chat platform the broker's account lives on: `mattermost` or `slack` |
| `WARD_MATTERMOST_URL` | `http://mattermost:8065` | Mattermost only: the server |
| `WARD_MATTERMOST_TOKEN` | — | Mattermost only: the bot approval cards are posted as |
| `WARD_SLACK_BOT_TOKEN` / `WARD_SLACK_APP_TOKEN` | — | Slack only: the app the cards are posted as, and the app-level token its socket is opened with |
| `WARD_APPROVERS` | — | CSV of usernames or ids that may answer |
| `WARD_APPROVAL_CHANNEL` | — | where cards go (empty = a DM to the first approver) |
| `WARD_APPROVAL_TIMEOUT_S` | `120` | how long a request waits before it is refused |
| `WARD_MAX_GRANT_S` | `3600` | ceiling over every policy's own window ceiling |
| `WARD_NOTICE_FOLD_S` | `900` | how long a run of automatic grants folds into one notice rather than posting again |
| `WARD_COMMAND_TOKENS` | — | Mattermost only: the `/ward` slash command's tokens (CSV). Empty = no operator surface in chat. Operator-grade: anything reaching the receiver with one of these can claim to be any user, and only the approver check that follows decides. On Slack the command is the app's own and needs no token |
| `WARD_CALLBACK_PUBLIC_URL` | `http://ward:8426` | Mattermost only: where its clicks, dialog submissions and the slash command are posted back to |
| `WARD_CALLBACK_SECRET` | written by the installer | Mattermost only: the segment under which the broker's receiver answers (`http://ward:8426/<secret>/…`); off it, 403. The broker cannot write its own env file, so `impi start` mints a missing one and says so. Same alphabet and length as `INTEGRATIONS_SECRET` |
| `WARD_OPERATOR_DIR` | `/var/lib/ward/operator` | where `ward init` puts the operator's identity — a different directory from the agents', because that one is mounted where the agents run |

## Tool confirmations

A tool that declares `requires_confirmation` is asked about before it runs — by
the engine, inside the tool server, so a call that skips the runtime and reaches
the server directly is gated all the same. The question is asked once, as a card
in the conversation, and the time a person takes to answer it does not count
against the turn's timeout (`RUNTIME_TIMEOUT` / `runtime.timeout`) — that timeout is
for a stuck runtime, not a slow human. It needs interactivity
(`INTEGRATIONS_ENABLED=true`): with
it off there is nobody to ask, and such a tool is left out of the agent's tool
list rather than offered and refused.

A call that is not allowed does not run, and the model is told which of three
things happened, because they call for different next steps: a person said
no (`declined by the user, so the call did not run and nothing was done…` —
final for that call, and the agent is told to say so rather than retry);
nobody answered before the card expired
(`INTEGRATIONS_UI_TIMEOUT`) — not a refusal, so the agent is told to ask the
person for their approval when they are back, or to go on with what needs
none, rather than retry; or there was nobody to ask. A scheduled turn with
nobody at the screen is the usual case of the second. In a turn an
application runs as a step nobody waits in (`TurnRequest.nobody_waits`) no
card is raised at all: the model is told `needs a person's confirmation, and
nobody can be asked in this turn`, and an `ask_user_*` tool `nobody can
answer a question in this turn` — say what it needs and finish.

A runtime's built-in named in a profile's `runtime.confirm`
([creating-agents.md](creating-agents.md#asking-before-a-built-in-runs-runtimeconfirm))
is asked about the same way, under the same settings: `TOOL_APPROVERS`
answer its card, `INTEGRATIONS_UI_TIMEOUT` ends it, `TOOL_MAX_GRANT_S` and
`TOOL_MAX_GRANT_S_BY_GATEWAY` cap its windows. With interactivity off it is
not left out of the tool list as a typed tool is: every call of it the
runtime asks about is refused (on `claude`, the calls Claude Code would ask a
person about — a read-only command runs unasked).

| Variable | Default | Purpose |
|---|---|---|
| `TOOL_APPROVERS` | `""` | who may answer a tool's confirmation card (CSV of platform user ids). Empty = the person whose message the turn answers: in a burst merged into one turn the newest one's author, for a scheduled task the person who scheduled it; a conversation that names no person is answered by anyone in it. One set for every agent and gateway — name ids from each platform in use (an application with a `PersonKey` names persons). A click from anyone else is told so privately and the card stays live |
| `TOOL_MAX_GRANT_S` | `900` | longest window a human may open for a gated tool (`0` = ask every time). A window covers that tool in the conversation where it was opened — another thread or direct message with the same agent is asked afresh |
| `APP_GATEWAYS` | `""` | the kinds of the gateways an application on the library builds itself (CSV of lowercase words, none of the engine's): only then may a profile's `runtime.tools_by_gateway` and `TOOL_MAX_GRANT_S_BY_GATEWAY` name them. `impi` builds none; see [building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md) |
| `TOOL_MAX_GRANT_S_BY_GATEWAY` | `""` | a ceiling of a gateway's own, CSV of `<gateway>=<seconds>` (`slack=900,mcp=0`); a gateway not named keeps `TOOL_MAX_GRANT_S`. `0` on a gateway where a cloud model asks: no "allow for…" on its cards, and a window opened elsewhere does not let a call from there through |
| `TOOL_CALL_GRANT_TTL_S` | `86400` | how long a one-call grant an application gives (`ToolGate.grant_call`, to go on with a turn nobody waited in) stays usable, in seconds, more than 0: one call of the tool with exactly those arguments, in that conversation, once. A person read that very call, so neither `TOOL_MAX_GRANT_S`, a gateway's `0` nor a tool that opens no windows stops it |

## Logging

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | root log level |
| `TELEMETRY_LOG` | `true` | the engine's telemetry — a turn ended, a tool ran, a card was answered — as INFO lines of JSON on logger `impi.telemetry` ([telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md)), so `LOG_LEVEL` at `INFO` or lower; off for a deployment that reads the events some other way |
| `TELEMETRY_STATE_S` | `60` | how often (s) the engine's state (sessions alive and busy, turns waiting) is told; `0` never |
| `TELEMETRY_OTLP_ENDPOINT` | `` | an OTLP/http collector's traces URL (`…/v1/traces`, Arize Phoenix, Langfuse, Jaeger): every turn's events go there as a tree of spans ([telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md)); empty = no traces; needs the `otel` extra (in the image) |
| `TELEMETRY_OTLP_HEADERS` | `` | headers on every request to the collector, `name=value` CSV (an API key) |
| `TELEMETRY_SERVICE_NAME` | `impi` | the service the spans belong to |
| `TELEMETRY_CONTENT` | `none` | `text` makes the telemetry carry a turn's input and answer and tool arguments (scrubbed of secrets, cut at 8000 characters) — on the spans as `input.value`/`output.value`, and in the log; `none` keeps the events to facts |

# Creating agents

An agent is three things: a **profile** (a directory of config), a **bot account**
on a chat platform, and its **token** in the engine's `.env`. You write the
profile; the operator provisions the bot and applies the change.

Profiles live under `AGENTS_PATH` (see [configuration.md](configuration.md)). The
engine's own `support` agent has an `agent-builder` skill that automates the steps
below — this document is its human-facing twin.

## Profile layout

```
$AGENTS_PATH/agents/<name>/
  agent.yaml                    # machine config (schema below); `name` MUST equal <name>
  SYSTEM.md                     # personality / instructions (any language) — required
  skills/<skill>/SKILL.md       # optional per-agent skills (listed in runtime.skills)
  .pi/                          # optional: the runtime's own files (settings.json, a permission policy)

$AGENTS_PATH/_extensions/<name>/index.ts   # optional shared tools; loaded for every agent once named in RUNTIME_EXTENSIONS
```

## `agent.yaml`

```yaml
name: <name>              # MUST equal the directory name
display_name: <Display Name>
role: <short-role>
description: <one line>
runtime:
  kind: pi                # OPTIONAL — the runtime the agent runs on: pi (the default, DEFAULT_RUNTIME)
                          # claude (Claude Code), codex (OpenAI's Codex) or antigravity
                          # (Google's Antigravity); see "Which runtime"
  system_prompt: override # OPTIONAL — SYSTEM.md in place of the runtime's own system prompt (the
                          # default), or `append`: after it (codex: append only, antigravity: override only; see "Which runtime")
  provider: openai-codex  # OPTIONAL — omit to inherit the engine default (DEFAULT_PROVIDER)
  model: gpt-6.1-sol      # OPTIONAL — omit for the default; agents may run different models.
                          # A provider needs a model, here or in DEFAULT_MODEL
  fallback_models: [other-provider/other-model]  # optional; tried in order when the model is down
  fallback_on: ['There are no healthy deployments']  # optional; failure texts (regular expressions)
                          # that move the turn on too, beside what the runtime retries; this is the default
  models:                 # optional; models a conversation may be entitled to beside the agent's own
    - openai/gpt-5-mini   #   (see "Models a conversation may run on"): provider/model, called with the
    - {model: openai/gpt-5, credential: connection:openai}  # platform's key, or with the person's own account
  timeout: 180            # seconds per turn (active time: waiting on a person does not count)
  idle_timeout: 120       # optional; seconds without a sign of life from the model — no text,
                          # no reasoning, no tool activity — before the turn is called stalled and
                          # stopped; not counted while a tool runs. 0 = never
  wrap_up_after: 0        # optional; active seconds after which the model is told, once, to stop
                          # calling tools and say what is done and what is left — so a long turn
                          # rounds off before `timeout` cuts it. 0 = never; must be below timeout
  loop_guard: false       # optional; the agent's loop guard, off by default — true for the
                          # defaults, or {repeat: 4, same_result: 4, calls: 40} (see "Loop guard")
  budget:                 # optional; what the agent may spend at the model (see "Budgets"); 0 = no limit
    tokens_per_turn: 0              #   told to round off at this many tokens in one turn, stopped a quarter past
    tokens_per_day: 0               #   the agent's day (UTC), in tokens…
    usd_per_day: 0                  #   …and in the runtime's own dollar estimate
    tokens_per_day_per_person: 0    #   each person's day with this agent
    usd_per_day_per_person: 0
  thinking: medium        # optional; how much the model reasons before it answers:
                          # off | minimal | low | medium | high | xhigh | max (the runtime's levels;
                          # omit for its default). An answer that comes back cut short, or not at
                          # all, after long reasoning is the sign to lower it.
  tools: [read, bash]     # the single capability allowlist (see "Tool gating")
  confirm: [bash]         # optional; built-ins of `tools` a person is asked about before a call
                          #   (see "Asking before a built-in runs")
  session_control: false  # optional; claude/codex/antigravity: a client may choose the runtime's session mode
                          #   and run its own /commands. Off by default — read "What turning it on
                          #   costs" first: a mode that does not ask takes the engine's gate away
  project_instructions: false  # optional; a turn a client gave a folder is told that folder's AGENTS.md
                          #   and CLAUDE.md (see "What a project says")
  tools_by_gateway:       # optional; a gateway named here gets only these of `tools`
    slack: [read]         #   (a subset), or {except: [bash]} for all but some;
    http: {except: [bash]} #   one not named gets them all
  tools_in_channels: [read] # optional; a channel or a thread, on any gateway, gets
                          #   only these (same forms) — a direct message, all of `tools`
  tools_by_credential:    # optional; a conversation whose model is called with a person's own
    connection: [read]    #   account (`connection`) or the platform's key (`platform`) gets only these
  skills: [<name>, ...]   # optional; bare names -> skills/<name>, or paths
  env: [MYSERVICE_*]      # optional; engine environment variables its process inherits
  confinement: agent      # optional; conversation | agent | off (default: RUNTIME_CONFINEMENT)
  confinement_read: [/srv/checkout]   # optional; more paths its process may read
  confinement_write: [state]          # optional; more it may write (relative = in the profile)
  network_ports: [8080]   # optional; TCP ports beside RUNTIME_NETWORK_PORTS its process may connect to
  shared_dirs: [crm-code] # optional; directories shared with every agent naming the same (see below)
  trusted_agents:         # optional; agents this one asks with no card, as the person (see "Handing a task on")
    jira: {secrets: [jira_token], connections: [jira], context: conversation}
  delegation_session: per_task   # optional; per_task | per_conversation — how this agent keeps the turns on
                                 # tasks handed to it (one session per task, or per asking conversation)
  packages:               # OPTIONAL, and only with agent containers (see below)
    apt: [ffmpeg]
headless: false           # optional; true = nobody talks to it: no gateway, no token, reached
                          # only when another agent hands it a task (see "Handing a task on")
```

Only `name` and `role` are required. Leave `provider`/`model` out unless the agent
needs a different backend or model than the engine default — different agents can
run different models. See [runtime-notes.md](runtime-notes.md) for how
provider/model are resolved.

### Which runtime

`runtime.kind` names the program the agent runs on. Four are here: **`pi`**,
the default (`DEFAULT_RUNTIME` names another); **`claude`** — Claude Code,
through its ACP adapter (`claude-agent-acp`, which the engine image ships;
[runtime-notes.md](runtime-notes.md#claude-code-acp)); **`codex`** —
OpenAI's Codex, through its ACP adapter (`codex-acp`, shipped the same way;
[runtime-notes.md](runtime-notes.md#codex-acp)); and **`antigravity`** —
Google's Antigravity CLI (`agy`, in the image only when it is built with it;
[runtime-notes.md](runtime-notes.md#antigravity-acp)). The profile is the same
either way — `SYSTEM.md`, `skills/`, the one `tools` allowlist, the engine's
tools, the limits — and the engine runs agents of every kind side by side, in
one process. What differs on `claude` (`codex` and
`antigravity` after it):

- **The model.** A `claude` agent calls Anthropic alone: `runtime.model` is one
  of Claude's names — an alias (`opus`, `sonnet`) or a full model id; omit it
  for the adapter's default — and
  `runtime.provider` is left out or says `anthropic`. The deployment's
  `DEFAULT_PROVIDER`/`DEFAULT_MODEL` describe its default runtime and are not
  applied to an agent on another one — a `claude` agent in a pi deployment runs
  on its own default, not on `openai-codex/...`.
- **How it gets in.** pi signs in once for the deployment (`impi login`). A
  `claude` agent signs in on its own, in its own home: `impi runtime login
  <agent>` (a Claude subscription, or a Console account) — or runs on the
  deployment's key (`LLM_API_KEY`, or `AGENTS_LLM_API_KEY__<AGENT>` for that
  one), which the adapter reads as `ANTHROPIC_API_KEY`. The engine's start-up
  report and `impi health` say which of the two each `claude` agent has, and
  name the command when it has neither.
- **What it has not.** A `claude` profile asking for what this runtime cannot
  do is refused at start, the reason in the log, rather than run without:
  `provider` other than `anthropic`, `loop_guard`, `fallback_models`, `models`,
  `budget.tokens_per_turn`, `thinking: off` or `minimal` (its effort starts at
  `low`). The daily budgets, `idle_timeout`, `wrap_up_after`, `tools_by_*`,
  skills, confinement and everything the engine does around a turn apply as
  on pi — with one difference under confinement, next.
- **Where its files are.** Beside the conversation memory the engine keeps,
  the adapter has a home of its own, `{DATA_DIR}/homes/<agent>/claude/`
  (its `CLAUDE_CONFIG_DIR`): the login and its transcripts
  ([storage.md](storage.md)). Every conversation of the agent runs in that
  one home, so at `confinement: conversation` the boundary pi draws between
  one conversation and the next is not there for a `claude` agent — its
  processes share its transcripts; the boundary is the agent
  ([security.md](security.md)). Nothing of Claude Code's own is read: no
  `settings.json` (the home's or a `.claude/` in the profile), no `CLAUDE.md`
  — `SYSTEM.md` is the whole of what the agent is told, unless
  `runtime.project_instructions` is on. Its skills are
  laid out for it beside the home, `{DATA_DIR}/homes/<agent>/claude-skills/`
  ([runtime-notes.md](runtime-notes.md#claude-code-acp)).
- **No container, no terminal.** A `claude` agent runs in the engine's process:
  one with a container of its own ([agent-containers.md](agent-containers.md))
  or asked for with `impi escape` is refused, and `impi agent sync` leaves it
  where it is and says so.

A **`codex`** agent shares all of that — its own sign-in, its home
(`{DATA_DIR}/homes/<agent>/codex/`, its `CODEX_HOME`) shared by its
conversations, the same refusals, no container — with its own rules
([runtime-notes.md](runtime-notes.md#codex-acp)):

- **The model** is OpenAI's: `runtime.model` one of its names (omit it for
  the adapter's default), `runtime.provider` left out or `openai`;
  `runtime.thinking` from `low` to `max` is Codex's reasoning effort.
- **`runtime.system_prompt: append`** is required — Codex takes `SYSTEM.md`
  after its own prompt only, and `override` is refused at start.
- **Few built-ins.** Codex reads and searches files through its shell, which
  the engine keeps off: `edit` and `write` are its patch tool, `web_search`
  its web search, and `read`, `bash`, `grep`, `find`, `ls`, `web_fetch` and
  `ask_user_confirm` are refused at start. The agent reads through the
  engine's tools and its skills. A write the allowlist refuses ends the turn,
  the person told which request it was.
- **How it gets in.** `impi runtime login <agent>` signs it in with a ChatGPT
  account (a code to type at OpenAI's page where no browser opens), or it
  runs on the deployment's key (`LLM_API_KEY` /
  `AGENTS_LLM_API_KEY__<AGENT>`, read as `OPENAI_API_KEY`). Not both: with a
  sign-in and a key, Codex uses the sign-in and never the key — the opposite
  of `claude` — and the start-up report warns.
- **Subagents.** Codex starts subagents of its own, and nothing turns that
  off; their writes are answered from the same allowlist.

An **`antigravity`** agent has a home and a sign-in of its own too
(`{DATA_DIR}/homes/<agent>/antigravity/`), and no container
([runtime-notes.md](runtime-notes.md#antigravity-acp)):

- **The model** is one Google serves: `runtime.model` a name `agy models`
  lists, `runtime.provider` left out or `google`; `runtime.thinking` is `low`
  to `max`, as far as that model goes.
- **`SYSTEM.md` is the whole prompt**: `system_prompt: append` is refused.
- **No shell**, as on `codex`: `read`, `edit`, `write` and `web_search` are
  the built-ins, and a skill needs `read`.
- **A project's own files are not applied** — hooks, `AGENTS.md`, `GEMINI.md`
  (with `runtime.project_instructions` the engine adds the text of `AGENTS.md`).
- **How it gets in.** `impi runtime login <agent>` signs it in with a Google
  account, which fits an agent that answers its owner alone: Google's terms do
  not allow sharing an account. For an agent others talk to, a Gemini API key
  (`LLM_API_KEY` / `AGENTS_LLM_API_KEY__<AGENT>`); with both, the key is used.

`impi agent add --runtime codex` and the `create_agent` tool write a `codex`
profile with `system_prompt: append` and `tools: [write]`, and an
`antigravity` one with `tools: [read, write]`; a profile written
with no runtime gets the scaffold of `DEFAULT_RUNTIME`.

**Built-in tools.** `runtime.tools` names the built-ins in the engine's words;
each runtime has its own names for them, and the adapter translates:

| in `tools` | pi | Claude Code | Codex | Antigravity |
|---|---|---|---|---|
| `read` | `read` | `Read` | — (refused) | `read_file` |
| `write` | `write` | `Write` | `apply_patch` | `write_file` |
| `edit` | `edit` | `Edit` | `apply_patch` (one tool for both) | `edit_file` |
| `bash` | `bash` | `Bash` | — (refused) | — (refused) |
| `grep` | `grep` | `Grep` | — (refused) | — (refused) |
| `find`, `ls` | `find`, `ls` | `Glob` (the one tool lists and finds) | — (refused) | — (refused) |
| `web_search`, `web_fetch` | — (a browser is a skill, [browsing](skills.md)) | `WebSearch`, `WebFetch` | web search; `web_fetch` refused | `search_web`; `web_fetch` refused |
| `ask_user_confirm` | the engine's yes/no card | `AskUserQuestion` (a question with choices) | — (refused) | — (refused) |

`ask_user_confirm` asks the person mid-turn and waits for the answer: on pi a
yes/no card; on `claude` Claude Code's own question tool, each question a card
of its choices — on a gateway someone can click back from, either way
([runtime-notes.md](runtime-notes.md#claude-code-acp)). A skill needs `read` and `bash` on `pi` and `claude`
(on `codex` neither, as both are refused there; on `antigravity` `read`); on `claude` the adapter adds its
`Skill` tool when the agent has any, and the engine hands the agent's skills
to Claude Code as a plugin of its own, under the agent's name
(`<agent>:<skill>` to the model). On `codex` no built-in runs a skill: Codex
hands the model a skill of the kit the engine lays out for it, and a skill's
scripts have no shell to run in. On `antigravity` the model reads the skill's
file itself, and its scripts have no shell either.

**`runtime.system_prompt`** says how `SYSTEM.md` reaches the runtime:
`override` (the default, on `pi`, `claude` and `antigravity`) hands it as the *whole* system
prompt, and `append` hands it *after* the
runtime's own: pi's, Claude Code's or Codex's built-in prompt first, the
personality after. Codex offers `append` alone, Antigravity `override` alone. `append` buys the runtime's own conventions (how it uses its tools,
its way of working in a directory) at a price the profile's author carries:
that prompt changes with the runtime's version, so an agent whose behaviour
you measure — an evaluation suite, a regression you compare release to
release — drifts with every bump of pi or of the adapter, through no change
of yours. Stay with `override` for an agent you measure; choose `append` for
one you want to behave like the runtime does out of the box.

`fallback_models` lists models, as `provider/model`, that a turn moves on to
when the agent's own model fails the way a service fails: overloaded,
rate-limited (429), 5xx, a connection that never completes. The turn goes on
there without anything being asked again, and the next message starts on the
agent's own model. A spent quota or a refused key is not such a failure, and
still ends the turn. Each model needs a login or a definition the runtime has
where the agent runs (`impi doctor` — `impi health` in a source checkout —
names one that does not). The deployment can set one list for every agent on
its default runtime (`DEFAULT_FALLBACK_MODELS`; a `claude`, `codex` or `antigravity` agent
has no fallbacks and is not handed it); `AGENTS_FALLBACK_MODELS__<AGENT>` overrides an
agent.

`fallback_on` names failures the runtime would not retry but that are, to the
person, a service that is down: regular expressions over the error's text, and
one that matches moves the turn on as a retried failure does. The default is a
gateway's word for a model it cannot reach (LiteLLM's `There are no healthy
deployments`); `[]` leaves the runtime's own judgement alone.

A model that takes the request and never answers is a failure only once the
runtime's own request timeout fails it — `httpIdleTimeoutMs` in the runtime's
`settings.json`, 300 seconds unless set — and `idle_timeout` ends the turn as
stalled before that, so the fallback models never get their turn. For an agent
with `fallback_models`, keep `httpIdleTimeoutMs` below its `idle_timeout`: in
the agent's own `.pi/settings.json` beside `agent.yaml` (that file is the
runtime's, read for the agent's process alone), or in the runtime's global
settings. `impi doctor` and the engine's start-up log warn when the order is
the other way round. It is the model's timeout alone: a tool call — a card
a person takes minutes over — is not cut by it.

### Models a conversation may run on

An agent runs on its own model for everyone — unless the application says a
conversation runs on another: its `Entitlement(model=…)`, asked every turn as
the tools are ([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md) "What a conversation
may do"). The profile is the ceiling: `runtime.models` lists what a
conversation may be entitled to beside the agent's own, each a
`provider/model` or `{model: provider/model, credential: …}`, and a model
named in neither ends the turn before it starts with the notice
`model_not_allowed` — the application's answer and the profile disagree, and
that is the deployment's to settle. `credential` says what the model is called
with: `platform`, the deployment's own key for the provider (the default, and
always the agent's own model's), or `connection:<provider>`, the person's own
account at the provider ([connections.md](connections.md) "A model on the
person's account") — the engine's model proxy (`MODEL_PROXY_ENABLED`, with
`MODEL_PROXY_URL__<PROVIDER>` naming the model's endpoint per connections
provider) signs the call with the account the conversation's person
connected, and the key never reaches the agent's process; with the proxy off
such a model does not run. A conversation on a
person's account falls back to nothing by itself (`fallback_models` would run
on the platform's key); the entitlement may name fallbacks of its own. The
process is started with the model as with its tools, so a change restarts it
and the conversation's memory goes on. Each model call's record
(`ModelCalled.credential`, [telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md)) says what it was
called with — whose spend it is.

`runtime.tools_by_credential` keeps a conversation on a person's own account
to fewer of `tools`: `{connection: [read], platform: {except: []}}`, in the
forms `tools_by_gateway` takes, keyed by the credential's kind. The turn gets
the tools on every list that applies — the gateway's, the channel's, the
credential's, the entitlement's own.

### Loop guard

A small model repeats a call that changes nothing, or varies it and gets the
same answer back, reads a refusal and tries again; nothing bounds a turn's
calls but `timeout`. `loop_guard` turns on a guard that runs inside the
agent's process, where the calls and their answers are, and refuses on three
counts, each per turn:

- `repeat` — the same tool with the same arguments (whatever order the model
  spelled them in), or nearly the same — nine words in ten in common — that
  got the same answer every time: the fourth such call is refused with a word
  to the model, the fifth is banned for the rest of the session. A call whose
  answer changes is progress (paging through results, a clock) and is left
  alone;
- `same_result` — the same tool answering exactly the same thing: the fourth
  time the answer carries a warning, two past that the next call, of any tool,
  is refused and the model is told to stop and report;
- `calls` — the fortieth call of a turn and every one after is refused, and
  the model is told to stop and report.

The guard sees the calls the model makes, not the ones a `run_python` program
makes through the engine: those are bounded by `TOOL_RUN_PYTHON_MAX_CALLS`
per program instead, and a tool the guard banned is still callable from a
program while the agent may call it at all.

`true` is those defaults; a map names its own (`{repeat: 3, calls: 20}`, the
rest at their defaults; `0` turns a rule off; a limit the guard does not know
is ignored with a line in the log). The engine hands the value on as written —
the limits, their defaults and what a refusal says are the guard's
(`runtimes/pi/extension/loopguard.ts` in the library), not the engine's. A refusal is a tool error the
model reads, with what to do instead; the log says `loop guard: <tool>
refused: …`. Off by default: a guard refuses the model's own calls, which an
agent that reads files in a loop on purpose does not want. It is the engine's
`LoopGuard` for cascades *between* agents that is always on; this one bounds
one turn. The runtime loads it as an extension beside the tool bridge — nothing
to install. The limits are baked into the agent's process, so changing them
starts a fresh one at the next turn (`impi reload`).

`SYSTEM.md` is the agent's true personality — who it is, its scope, its house
rules. Write it in whatever language the agent should think in. The engine hands
it to the runtime as the whole system prompt (`pi --system-prompt`), in place of
the runtime's own, and a profile without one is refused at startup rather than
run on the runtime's default. Nothing else is read into the prompt: an
`AGENTS.md` or `CLAUDE.md` in the profile or in the agents directory is a file
like any other (`--no-context-files`), always. Those of a folder a client gives
the agent to work in are another matter
([below](#what-a-project-says-runtimeproject_instructions)).

`runtime.packages` is read only by a deployment that gives each agent [a
container of its own](agent-containers.md), where it becomes that agent's image.
It is ignored otherwise — with one shared container there is no per-agent image
to put a package in. The same goes for a `Dockerfile.include` beside
`agent.yaml`, which is how an agent asks for something a package list cannot say.

### What a project says (`runtime.project_instructions`)

A program beside the engine may give a conversation a folder to work in (`cwd`,
[ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md#the-folder-the-agent-works-in)). With
`project_instructions: true` the agent is told what that folder says to whoever
works on it: the text of its `AGENTS.md` and `CLAUDE.md`, in the system prompt
after `SYSTEM.md`. Off by default, and the same on every runtime. (An agent in a
container of its own is given no folder: a turn that names one is refused.)

- **The engine reads them, as text.** The setting makes nothing of the project
  run or load: not its hooks, settings, MCP servers or skills. What a runtime
  takes from the folder by itself is another matter: `pi` runs the extensions in
  the folder's `.pi/`, setting or no setting, and `codex` lists the project's
  skills.
- **Only the folder itself, only in a turn that was given one** — by a client
  (`cwd`), or by an application (`TurnRequest.cwd`). Not the folders above, not
  the profile directory; a turn the engine starts itself — a scheduled task, a
  task handed on, the turn on its answer — and a chat's have no folder.
- **Both files when both are there**, the same text once. A line `@other.md`
  inside is not opened. Past 32 KiB for the two together the text is cut, and
  the agent told where the whole of it is.
- **The agent's own instructions come first.** The text is quoted as the
  project's, and the agent told to keep to `SYSTEM.md` where the two disagree.
  That is an instruction to a model, not a lock: what the agent may *do* stays
  with `tools`, `confirm` and the confinement, which no text changes.
- **A changed file counts from the next turn.** The process is started
  again with the new text and goes on with the conversation; the log says
  `agent <name>: project instructions of '<folder>' changed: AGENTS.md (… chars)`.

**An agent that may write in the folder can write its own instructions**, for
its later messages and for every other conversation given that folder. Turn this
on for projects you trust, and read the changes to those files as you would
read a change to code.

## Tool gating

`runtime.tools` is the **one allowlist** over three kinds of tools at once:

- `pi`'s built-ins: `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`.
- tools registered by an extension (`_extensions/<name>/index.ts`) the
  deployment enabled: an extension is code in every agent's process, so being
  present in the directory is not enough — `RUNTIME_EXTENSIONS=<name>,…` in
  `.env` names what loads, and the engine logs what is present but not named.
  `impi doctor` lists both.
- the engine's typed tools (e.g. the multi-agent choreography tools).
- the tools of an MCP server the deployment declared (`impi mcp add`, see
  [mcp.md](mcp.md)): `mcp__<server>__<tool>`, or every pinned tool of a server
  as `mcp__<server>__*` — the one pattern the list accepts.

Naming a tool is the only way to enable it; an **empty list means the agent gets
no tools at all**.

An agent on several gateways may be allowed less on one of them:
`runtime.tools_by_gateway` maps a gateway kind (`mattermost`, `slack`, `ws`,
`http`, `mcp` — the library's gateway, which `impi` does not run — or
`delegation` and `trusted-delegation` for the turns on a task another
agent handed on or asked of it, and a gateway an application on the library
builds itself once `APP_GATEWAYS` names it) to
the names of `tools` a conversation there may use — a subset,
checked when the profile loads — or to `{except: [names]}`, every entry of
`tools` but those (each named as `tools` writes it, `mcp__<server>__*`
included), which is the form to take a few tools away from one gateway: a
tool added to `tools` later reaches that gateway without a second edit. A
gateway not named gets the agent's whole list, `[]` gives a gateway no tool at
all. `runtime.tools_in_channels`, in the same forms, narrows what a conversation
other people read — a channel, a thread in one — may use, on every gateway:
the turn there gets the tools on both lists, the gateway's and this one's,
while a direct message (and a thread answering one) keeps the gateway's list.
It is where a channel bot keeps to the few tools whose output the room may
see. A conversation on such a gateway
runs with a profile narrowed to that list — the runtime's allowlist, the
manifest the process advertises and the tool server's door all agree — and a
tool outside it is refused there whatever the process claims. The engine does
this through the same entitlement mechanism an application uses for its own
rules ([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)) — the mechanism an
application also uses to hold a tool's declaration back until the model asks
for it (`Entitlement(deferred=…)`): such a conversation's process gets the
runtime's `tool_search` beside its list, whether or not the agent named it.

Two rules to remember:

- **Skills need `read` + `bash`** to function on `pi` and `claude` (the agent
  reads `SKILL.md` and runs its scripts via `bash`). On `codex` neither is
  needed — both are refused there: Codex hands the model the skill, and its
  scripts have no shell.
- A typed tool is **dropped** (and logged) if none of the agent's gateways or
  its config provides a capability it requires — e.g. widget tools when
  interactivity is disabled, or `send_ephemeral` on a gateway that can't post
  ephemeral messages. An agent on several gateways keeps a tool one of them can
  serve; a call from a gateway without the capability is refused with
  `not available through this gateway`.
  Capabilities per gateway: Mattermost and Slack provide channel administration
  and ephemeral messages; the ws and http gateways provide neither. Widgets
  depend on interactivity being enabled; on ws they degrade to text for a
  service speaking protocol 1 — for one speaking protocol 2 a confirmation, a
  question the turn waits on and a screen are live, while a click on a
  fire-and-forget widget finds nothing waiting — and the
  http gateway withholds the fire-and-forget ones and forms altogether (a
  program polling a journal cannot follow the turn a click would start — only
  what blocks the turn, a confirmation, is answered there). So a tool listed by
  an agent whose gateway lacks the capability simply isn't advertised to it.
  Tools that need confirming (`requires_confirmation`) are withheld when
  interactivity is off: there is nobody to ask.
  - **`read_channel`, `get_channel_members` and `read_message` return other people's text**,
    wrapped as `{"untrusted": true, "note": …, "data": …}` with one standard
    sentence telling the model it is information, not instructions. Your
    own tool declares `returns_untrusted = True` for the same treatment.
  - **`send_ephemeral`** posts a message only one user sees (the turn's user by
    default, or a given `@username`). **Mattermost gates this behind the
    `create_post_ephemeral` permission**, which a bot account lacks by default —
    grant it to the bot's role (e.g. `mmctl permissions add system_user
    create_post_ephemeral`, or via the System Console) or the tool returns a
    permission error. The engine's own whispers in a channel need it too — a
    tool's confirmation card and a notice meant for one person: without it the
    card is asked in the open and the log says `tool gate: could not ask …
    alone … asking in the open`. Slack bots can post ephemeral messages out
    of the box.
- Every tool also says whether its work can be undone (`destructive`, true
  unless its author says otherwise; the engine's own widgets, listings and
  reads say false, an MCP tool follows its trusted server's hint). The engine
  confirms by `requires_confirmation`; an application that lets some calls
  through without a card may let through only a tool that says false.
- **Built-ins work relative to the profile directory** (the runtime's cwd) — so
  relative state like a skill's `state/*.json` lands there. To read data that
  lives elsewhere (a mounted repo, a docs folder), give the agent the **absolute
  path** in its SYSTEM.md, or wrap access in your own typed tool with a pinned
  root. See [runtime-notes.md](runtime-notes.md).
- **An agent that receives files needs `read` (and usually `bash`)**: a picture
  is shown to the model on its own, but a PDF or an archive arrives as an
  absolute path it has to open itself. See [files.md](files.md).
  - **`schedule_task`** / `list_tasks` / `pause_task` / `cancel_task` schedule
    work for later in this conversation — a reminder, a daily digest. Creating
    one answers with the next few fire times; read them back to the person. See
    [tasks.md](tasks.md).
  - **`read_message`** reads one message of the conversation whole, by its
    id. The history in the prompt cuts a long message (a bot's answer of
    many blocks) and says so: `[… N more characters — read_message("<id>")
    reads it whole]` — that hint shows only where the turn may call this tool
    (named in `runtime.tools`, and not narrowed away for the gateway or the
    conversation).
    It reads only the conversation of the turn — its thread, a direct message
    whole, or the channel a channel conversation is with that channel's
    threads — up to 150 000 characters; on http and ws, and in a task another
    agent handed on, it finds nothing, and what it returns
    is marked as other people's text. A program (`run_python`) may call it.
  - **`send_file`** posts a file back into the conversation. It reads only from
    the agent's own profile directory, its conversation's attachment directory
    (`$AGENT_FILES_DIR`) and the folder the turn works in when a client named
    one (`cwd`) — not `/tmp` — so an agent that generates something must write
    it in one of those first.
  - **`delegate`** hands a task to another agent of the deployment, through
    the engine: see "Handing a task on" below. `delegation_status` asks
    after a task by its id, `cancel_delegation` calls one off — three tools,
    each named in `runtime.tools`; all need `INTEGRATIONS_ENABLED=true` (the card).

### Asking before a built-in runs (`runtime.confirm`)

A typed tool asks a person by its own declaration (`requires_confirmation`).
A runtime's built-in — its shell, its file edits — asks when the profile says
so:

```yaml
runtime:
  tools: [read, bash, edit]
  confirm: [bash, edit]   # their calls wait on a person's yes (on claude: those Claude Code asks about)
```

Each call of a tool named there that the runtime asks the engine about puts
up the card a confirmed typed tool puts up, in the conversation, and the call
runs only on a yes — on `pi` every call, on `codex` every patch, on `antigravity` every
`read`, `edit` and `write`, on `claude`
the calls Claude Code itself would ask about (below): the same people
answer it (`TOOL_APPROVERS`, else the person whose message the turn answers),
it expires after `INTEGRATIONS_UI_TIMEOUT`, "allow for…" opens a window on
that tool in that conversation up to `TOOL_MAX_GRANT_S` (a gateway's own
ceiling in `TOOL_MAX_GRANT_S_BY_GATEWAY`), and the answer is in the ledger. The turn's clock stands while it
waits; stopping the turn withdraws the card. The card is headed `wants to run
<tool>.` with the runtime's own name for the tool (`bash` on pi, `Bash` on
Claude Code, `apply_patch` on Codex) and shows what the call would do: a
change to a file as a diff (`Change a file`), a file written whole as its
path and its first 40 lines (`Write a file`), a command as the line it runs
(`Run a command`, marked dangerous), anything else as its arguments — under
the runtime's own title for the call when it gives one. Every file a change
names is listed: one whose change the runtime did not show (Codex leaves out
the diff of a file over 1 MiB and the source of a move) is a row `File, no
diff shown`, and the card is marked dangerous; an edit that replaces every
occurrence says `Replaces: every occurrence`.

Names are written as `runtime.tools` writes them, each once (a repeat is
dropped); no `confirm` means nothing is asked, as before. The profile fails
to load on `runtime.confirm must be a list of tool names`, `runtime.confirm
has an empty tool name`, or `runtime.confirm names 'bash', which runtime.tools
does not: a person is asked about the calls of a tool the agent has`. A name
that is not a built-in of the agent's runtime is refused at start:
`runtime.confirm 'create_agent' is not a built-in tool of this runtime: a
typed tool asks by its own declaration, and only a built-in's calls are asked
about here`. The built-ins are pi's `read`, `bash`, `edit`, `write`, `grep`,
`find`, `ls`; on `claude` those and `web_search`, `web_fetch`,
`ask_user_confirm`; on `antigravity` `read`, `edit`, `write` and
`web_search`; on `codex` `edit`, `write` and `web_search` — and since
`edit` and `write` are both Codex's patch tool there, naming either asks about
every patch.

A built-in the runtime runs without asking the engine cannot wait on a card,
so naming it is refused at start too: `web_search` on `codex` and `antigravity` —
`runtime.confirm 'web_search' is never asked about on this runtime: Codex runs
its web search at OpenAI's side without asking the engine (take it out of
confirm, or out of tools)` — and `ask_user_confirm` on `claude`, whose
question reaches the person as a form, never as a permission request. A
profile refused at start does not run: the reason is in the log and in `impi
health`, and a reload keeps the profile that ran before.

On `claude` the other built-ins are accepted, but only the calls Claude Code
itself would ask about wait: a shell command it judges read-only (`ls`,
`cat`, `git status`), a read or search inside the agent's working folder and
a fetch from a host it preapproves run without the engine being asked; an
edit or write, a command that is not read-only and a read outside the
working folder do wait. `confirm: [read]` on `claude` therefore asks only
about reads outside the working folder.

What a person is never asked about: a call `runtime.tools` does not allow
(refused, as ever), a call in a conversation narrowed so it no longer has the
tool (`tools_by_gateway`, `tools_in_channels`, an application's entitlement),
on every runtime but `pi` a write into the runtime's own home or one that
names no file — each refused without a card — and on those a
request that offers no "allow once": a yes is never answered "always", so the
call is refused unasked. Where nobody can be asked —
interactivity off (`INTEGRATIONS_ENABLED=false`), a turn nobody waits in, a
memoryless run, an MCP client's `read` token — the call is refused and the
model told why. Unlike a typed tool that must be confirmed, a built-in named
here is not taken out of the agent's tool list where nobody can be asked: the
agent keeps it, and every call of it is refused. What the model reads on a no,
per runtime, is in [runtime-notes.md](runtime-notes.md#asking-before-a-built-in-runs).

All of this holds while the session is in the mode that asks the engine. An
agent with `runtime.session_control` on can be put in a mode that does not
(next), and then nothing in this section is asked.

### The runtime's modes and commands (`runtime.session_control`)

Claude Code, Codex and Antigravity keep a session in one of several *modes* — how much
the runtime asks before it acts — and have commands of their own (`/status`,
`/review`, `/compact`) that a prompt starting with `/` runs instead of
reaching the model. The engine keeps every session in the mode that asks it
(`default` on `claude` and `antigravity`, `read-only` on `codex`) and never hands the runtime a
person's `/` as a command. `runtime.session_control: true` hands both to the
agent's clients:

```yaml
runtime:
  kind: claude
  session_control: true   # off by default; read "What turning it on costs" below first
```

With it on:

- **Modes.** The runtime's modes — the one in effect and every one it offers,
  under its own names and descriptions — and its commands travel as
  `session_modes` and `runtime_commands` events of the turn: at the first
  turn of a process, and whenever either changes. A client chooses a mode
  with a `set_mode` frame on ws or `POST …/conversations/{conversation}/mode`
  on http
  ([ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md#protocol-2-following-turns-whole),
  [http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md#post-v1agentsagentconversationsconversationmode)),
  an application through `ModeSetter` ([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)).
  Every mode the runtime offers is accepted — the engine keeps no list of its
  own — and only on a live session: before the conversation's first turn
  (or after its process was reaped) the answer is `no_session`; run a turn
  first. The mode a client chose is remembered for the conversation, in the
  store: a later process of it — after the idle reaper, a reload, an engine
  restart — is put back in it, and a reset of the conversation forgets it. A
  mode the runtime moves to by itself is told (a `session_modes` event) but
  not remembered; when it is one that does not ask, the log warns of it too.
  With the setting off no event is sent; the warning still comes if the
  runtime moves itself to a mode that does not ask.
- **Commands.** A person's message that starts with `/`, alone in its turn,
  goes to the runtime as written, on every gateway the agent is on — ws,
  http, MCP, a chat — and the runtime runs it: no speaker line, no history,
  no picture. A `/` inside a batch of several messages, in a message with a
  file, from the engine (its own commands, a reaction's command, a scheduled
  `turn` task) or from another agent reaches the model as text, as it always
  did. A command is never put into a running turn: it waits, and is a turn
  of its own. Nor is a command the conversation's first turn — its first
  message, or the first after the runtime lost its memory of it: that turn
  replays the history to the model, which a command would skip, so the
  message reaches the model as text with its speaker line; send the command
  again once the conversation is under way. A scheduled `prompt` task — a
  memoryless run of a prompt the model may have written — is never a
  person's command: one starting with `/` is refused, as with the setting
  off.
- **Chats.** Slack and Mattermost take a message that starts with `/` as
  their own slash command: they answer one they do not know themselves and
  do not deliver it, and `/status` may be the platform's own. A runtime's
  command reaches the agent from a chat only where the platform delivers the
  text. Choosing a mode from a chat takes something the application builds
  on the shared `set_mode` port; impi builds none.

With it off — the default — none of that: the session stays in the mode that
asks, a person's `/` reaches the model with their speaker line, and a `prompt`
task starting with `/` is refused (`AcpSlashCommandRefused`). Turning it off
(and reloading) restarts each conversation's process at its next turn, in the
mode that asks; a remembered mode is not put back while the setting is off,
and stays noted for when it is turned on again. The value is `true` or
`false` (`runtime.session_control must be true or false`, and the profile
does not load). `pi` has no modes or commands of its own to hand over: a
`pi` agent with the setting is refused at start — `runtime.session_control:
this runtime has no session modes or commands of its own to hand a client
(leave it out, or run the agent on a runtime that has them)`.

#### What turning it on costs

**The engine's gate is consulted only while the runtime asks it, and a mode
that does not ask takes the gate away.** Turn the setting on only for an
agent on a personal machine, or behind a client you trust — one person and
their own agent — and not for an agent many people talk to.

- **Modes that do not ask.** On `claude`: `acceptEdits` (an edit or a write
  runs unasked), `auto` (Claude Code's own classifier decides) and
  `bypassPermissions` (nothing is asked) — the last two only where Claude's
  adapter offers them. On `codex`: `workspace-write` (a write inside the
  workspace runs unasked), `agent` (only what Codex's own review calls unsafe
  is asked) and `agent-full-access` (nothing is asked). Still asking:
  `default` and `plan` on `claude`, `read-only` on `codex`, and
  every mode of `antigravity` (`default`, `accept-edits`, `auto`, `plan`). Claude's
  `dontAsk` is not offered (`unknown_mode`).
- **What stops holding in such a mode, for that session:** whatever the
  engine decides when the runtime asks it — `runtime.confirm`, the refusal of
  a write into the runtime's own home and the refusal of a write that names
  no file. The runtime runs its built-ins without a permission request, so
  the engine is never asked; only the process's confinement still holds
  (Landlock, or the gVisor sandbox — and at `confinement: off`, nothing). The allowlist of
  built-ins (`runtime.tools`) holds where the runtime is started with only
  those: a `claude` session has only the built-ins `runtime.tools` names, in
  every mode. On `codex` it does not hold for writes: Codex's patch tool is
  always there, and the allowlist kept it from writing only by refusing its
  permission requests — in a mode that does not ask, an agent without `edit`
  or `write` writes all the same. Codex's shell is switched off in its
  settings, not by a mode, and stays off. (Checked: Codex in `agent` wrote a
  file with no permission request.) The engine's own typed tools are still
  checked at the tool server, which no mode reaches.
- **Commands run as the runtime has them.** The engine lists none and
  filters none; the list is the runtime's — Codex's includes the skills
  cached in its home (`$openai-templates:*`). Some have side effects: Claude's
  adapter's `/plugin marketplace add <url>` installs code from anywhere into
  the agent's home; Codex's `/logout` signs the agent's account out, for every
  conversation, until `impi runtime login` again; `/mcp` reconnects servers;
  `/review` and `/compact` spend tokens; Codex's `/status` prints the account's
  email, plan, session id and credits into the conversation, for whoever reads
  it.
- **Everyone the agent answers has it.** Who may choose a mode or run a
  command is not the engine's to decide: anyone who can write to the agent
  can run a command, and any ws service or http caller allowed the agent can
  set a mode, for every conversation it holds. Narrow it in front — the
  services and callers you hand a token, the application's own rules.
- **A command is a person's message, as the gateway tells it.** Whatever
  a gateway hands the engine as a person's message counts: on Mattermost a
  post through an incoming webhook reads as a person's (only a bot's own
  posts are told apart), so a webhook post starting with `/` runs as a
  command; so does a message a model posts as the person through a tool that
  writes with their account (a connected account, an MCP server), and an
  MCP client's message — an MCP client is usually a model
  ([security.md](security.md#known-limits)).
- **The log says so each time.** Every time a session enters a mode that
  does not ask, the engine logs a WARNING: `agent <name>: conversation <id>
  is in mode '<mode>' (<how>), in which the runtime does not ask the engine
  before it acts: …`, `<how>` being `chosen by a client`, `restored in a new
  process` or `the runtime's own change`.

## Programs over many records (`run_python`)

An agent that reads a lot to answer — every issue of a query, a week of
alerts, a list to compare with another — spends a call of the model per item,
and every result sits in its context. Name `run_python` in `runtime.tools` and
it can write one program instead: the program calls the agent's tools itself,
in parallel, keeps what they return, and hands back only what it computed.

```python
issues = await call("jira_search", {"jql": "project = OPS and resolved >= -7d"})
details = await call_many("jira_get_issue", [{"key": i["key"]} for i in issues["issues"]])
by_owner = {}
for d in details:
    if "ok" in d:
        owner = d["ok"]["assignee"] or "nobody"
        by_owner[owner] = by_owner.get(owner, 0) + 1
by_owner
```

- **What a program may call:** the agent's own tools that declare `read_only`
  — through the same checks as a call the model makes (the conversation's
  set, the gateway, the turn's entitlements, the person's connections). A
  tool that changes something, posts, or asks a person is refused there
  (`this tool can only be called directly`): that is a call the model makes
  itself, where a card can ask. Not the runtime's own tools either (`read`,
  `bash`). `tools()` lists what is left. A program may call an MCP tool only
  when its server is `trusted`, marks it `readOnlyHint`, `confirm:` does not
  name it and it takes no person's file — `safe:` never makes a tool callable
  from a program ([mcp.md](mcp.md)); your own tool says `read_only = True`
  ([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)).
- **The language** is a subset of Python 3.14 run by Monty: `json`, `re`,
  `math`, `statistics`, `decimal`, `datetime`, `collections`, `itertools`,
  `functools`, `dataclasses`, `asyncio.gather`; no other imports, no files, no
  network. A wrong type stops the program where it happens, with what it
  printed by then; `TOOL_RUN_PYTHON_TYPE_CHECK=true` checks the types before
  it runs instead — stricter than the code a model usually writes (a dict
  whose values differ in type needs an annotation, and the refusal says so).
- **Limits** are the tool's settings in `.env` (`TOOL_RUN_PYTHON_*`, see
  [configuration.md](configuration.md)): 300 calls and 8 at once, 120 s,
  256 MB, a result of 16 000 characters, 256 KB of arguments to one call and
  1 MB to one value kept with `stash()` — a call or a value over its limit is
  refused: in `call_many` that item comes back as `{"error": …}` and the rest
  go on; a plain `call()` or `stash()` raises into the program, which stops
  unless it catches the error. A longer result is handed over cut;
  where attachments are on (`ATTACHMENTS_ENABLED=true`) it is stashed in the
  conversation whole, with its id, and the next program takes it back with
  `await unstash("<id>")` — or the model computes what it needs inside the
  program, which is the better answer. Without attachments there is no stash:
  the result is only cut, and `stash()`/`unstash()` fail.
- A result that holds what a tool returning other people's text returned is
  marked as such, like that tool's own result — and so is the program's
  failure once it has read such text (an error may quote it, and what the
  program printed is shown).
- On `pi`, the runtime's own `codemode` is not offered: a profile naming it is
  refused. `run_python` is the same idea on every runtime, held to tools that
  only read.

## Handing a task on

An agent that wants another's work — a model better at the task, or one
allowed what it is not — calls `delegate` with the other agent's name (as
`list_agents` gives it), the task as a message, and up to five files by
absolute path under the rules of `send_file`. The engine then opens a turn of
that agent **on the task alone**: a conversation of its own
(`delegated:<task id>`), a fresh session for every task, nothing of the
asker's thread in it and no memory of an earlier task (unless its own
`runtime.delegation_session` is `per_conversation`, below) — the other agent reads
the task, the files and nothing else. The files are copies, taken the moment
the person allowed and placed in that conversation, where the other agent's
process may read them and the asker cannot reach them: what the card showed is
what the task carries, and a file that changed between the card and the yes
is refused instead. A file the person sent in the asker's conversation goes
under the name they gave it and arrives as the person's file in the task's
conversation — the other agent's tools that take only a person's file find it
there; a file under the attachments directory that this conversation did not
receive (another conversation's) does not go at all, while the asker's own
files — its directory, the temporary one — go as before. When that turn ends, the engine opens a turn of the
asker's in the asker's conversation with the answer, quoted as the other
agent's words (a `[context <tag>: event reported by <agent> (agent)]` block,
data rather than instructions; the answer is kept to 20 000 characters) and
one line saying what came of the task: `finished`, `failed at`, `ran out of
time on` (the other agent's own `runtime.timeout`), with the task id.
Asynchronous: the call ends at once with the task id; the asker goes on, and
the answer is a later turn. If the asker's conversation is still mid-turn when
the answer is ready, the engine offers it again every few seconds for ten
minutes, then leaves it in the task's record (`undelivered` in the log and in
`delegation_status`) — `delegation_status <id>` says where a task stands (and,
while it runs, what the other agent is doing; with no id, every task still
running from the conversation) and
gives the answer again; `cancel_delegation <id>` stops the other agent's turn,
and no answer comes. A task still running when the engine stopped is ended as
failed when it starts again (`engine restarted`), and the asker is told (a
trusted task's asker is not: its turn is gone with the process).

The turn on a task runs **as the person behind it** — the one whose message
the asker's turn answered, who read the card — with the asker's turn
attributes beside `delegated_by`, `delegation_task`, `on_behalf_of_gateway`
and `on_behalf_of_direct` (whether the person's conversation is theirs
alone), so an application's admission or entitlement rule
decides for that person, and telemetry counts the turn as theirs. It runs
through the engine's own door, the `delegation` gateway, with less than the
agent's other conversations have: nothing that needs a person who could
click, confirm, be told privately or be acted for — no widgets, forms,
ephemeral posts, confirmed tools, connected accounts — and nothing that
belongs to a conversation of somebody's: no `send_file`, no channel
administration, no scheduling, no `delegate` of its own. A tool the other
agent would have had to confirm is refused there: there is nobody to ask.
`runtime.tools_by_gateway: {delegation: [...]}` narrows further, to the few
tools a task needs. Files the other agent writes stay in its own working
directory and cannot be sent back. For files to go back and forth, give both
agents a shared directory (`runtime.shared_dirs`).

A **headless** agent (`headless: true` in `agent.yaml`) is one nobody talks
to: it has no gateway and needs no platform token — the engine runs it, lists
it in `list_agents` without a platform identity, and reaches it only through
`delegate`, `ask_agent` or `ask_agent_later`. The shape for a specialist on another model: a reviewer, a coder,
a translator, that does one thing for the agents people do talk to.

Confirmed, always and for every task: the card names the agent, its model
(`AgentInfo.model`), the task whole and the files — by their paths, a text
file as written under its name (cut past 6000 characters, and said to be),
one that is not text by name and size. The card offers no window: a person
reads exactly what leaves before it goes, which is what lets an agent that
holds what another may not see still have that other's work. Works wherever
a card can be answered — the chat gateways and the http panel; not on `ws`:
which protocol a service speaks is known only once it connects, and a
protocol-1 service answers no card. See
[security.md](security.md#one-agent-and-another).

### Asking an agent you trust

The task above crosses a boundary: an agent that must see no more than the
task. A **specialist of the same person's** is the other case — the same
model and deployment, acting for the same person, that only knows more of
one area (Jira, say) and holds its tools. For that one the card on every
hand-off decides nothing, and the asker needs the answer in its own turn.
The asker's profile says whom it trusts, and what each trusted agent is
handed of the person's:

```yaml
runtime:
  trusted_agents:
    jira:
      secrets: [jira_token]   # turn secrets handed over, by name; default none
      connections: [jira]     # the person's connected accounts at these providers; default none
      context: conversation   # task (default) | conversation: the conversation so far goes too
      outlives_turn: true     # a task not awaited goes on after the asker's turn, answered
                              # as a later turn of the asker's; default false: called off with the turn
    notes: {}                 # trusted, handed nothing of the person's
```

Trust is the asker's to declare — it is the asker that hands over what is
the person's; an agent named that does not run here is refused when asked.
The tools need what `delegate` needs — `INTEGRATIONS_ENABLED=true`, and a
gateway other than `ws`. The asker then has three more tools, each named in
its `runtime.tools` to be there: **`ask_agent`** (agent, task, files) hands a task to a trusted agent
with **no card** and waits, returning the answer in the same call;
**`ask_agent_later`** (the same arguments) returns a task id at once, so the
asker can ask several agents in a row, and **`await_agents`** (task ids) waits
until they have ended and returns each one's status, answer and notice — the
asker's turn waits on them the way it waits on a card, its own timeout paused.
`ask_agent_later` exists only where somebody reads the conversation between
turns (the `read_later` capability — every gateway but `mcp`, where a program
calls a tool and leaves): elsewhere the asker has `ask_agent` alone, and a
task cannot be left behind by the turn that asked. The trusted agent's
turn runs through its own door, `trusted-delegation`, **as the person**: with
the named secrets of the asker's turn (the same values, in memory, never
stored), the person's connected accounts at the providers `connections`
names (the engine's connection rule reads the person's own gateway from the
turn, and the specialist's tools get those providers alone), and
the asker's turn attributes. Its **confirmed tools work**: a card it raises is
posted in the asker's conversation — the same thread or journal the person is
watching, and every other gateway that conversation is live in, as a card of
the asker's own is — by the asker's own bot, with the agent's name ahead of
the title ("jira: Create issue"); the same person answers it, on whichever
copy, and the answer closes them all. The asker's progress shows the trusted
agent's steps under its name (`jira · Reading PROJ-7`) and says "waiting for
you" while its card is up, and a platform that shows the conversation's state
(Slack's agent session) shows it waiting. What is said to the person in the
trusted agent's turn reaches them there too, under its name — the turn was
not admitted, a tool's note about the turn ("jira: Your session expired") —
but not how that turn ended (`empty_answer`, `truncated`, `timeout`, …): that
is the `notice` `await_agents` returns, for the asker to put in words. What
it still may not do:
widgets, forms, ephemeral posts, channel administration, `send_file`,
scheduling, handing on again. With `context: conversation`, the asker's
conversation so far goes with the task as a context block — the thread or the
channel's recent messages, as the platform keeps them; a direct message's
history is the asker's memory alone and nothing goes — nor on `http` or `ws`,
which keep no thread the engine can read; a direct message answered in a thread
hands that thread. **A trusted task ends
with the asker's turn**: if the asker answers without awaiting, or is stopped,
the tasks still running are called off (`asker_turn_ended`), since what they
were handed was that turn's — and the person is told so in the conversation,
since the asker may have promised an answer. A trust may say otherwise:
`outlives_turn: true` lets a task not awaited **go on after the turn** — "I
have passed it to the specialist and will report back" is then true. The task
loses its link to the turn: its steps show nowhere, a card it raises finds
nobody to answer (its tools get "a task's turn answers to no person who could
confirm"), and its answer comes back as a turn of the asker's, as a delegated
task's does — under the scope the application gives that turn (it proves the
person again and hands the turn the secrets it holds for them), or not at all
when the application refuses, which the person is told in its words. Note the
secrets handed with such a task stay with it until it ends; name none for a
trust that outlives the turn and hand accounts through `connections` instead.
`delegate` to a trusted agent still works as to any other — with a card, as a
turn of its own, nothing of the person's.

**Asking after and stopping.** `delegation_status` with a task id says where
it stands — while it runs, what the other agent is doing right now (its latest
remark or call) and how many calls it has made; with no id, every task still
running from this conversation and what each agent is on, which is how an
asker answers "what is the specialist doing?". `cancel_delegation` calls a
task off, `ask_agent_later`'s as well as `delegate`'s. An application's own panel
lists a conversation's running tasks and stops one through the engine
([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)).

An agent asked again and again from one conversation — with `ask_agent` or
`delegate` — can keep
**one session per asking conversation** instead of one per task:
`runtime.delegation_session: per_conversation` in its own `agent.yaml` (the
default is `per_task`). It then remembers the project and the fields from the
last task; a different asking conversation is a different session still. That
memory is the asked agent's, under a key of its own, and **outlives whatever
the asking conversation does with its own**: an application that lets a person
start a conversation over and forgets only the asker's session leaves the asked
agent remembering the last conversation and answering from it. The application
forgets both at once (`forget` in the delegation service — see "Building an
app"). `impi` starts no conversation over while it runs; `impi sessions delete`
takes the asked agents' conversations along with the one it deletes.

## Asking with controls (widgets and forms)

Four tools let an agent ask with real controls instead of prose. Each **declares
that it speaks to the user**: what it posts IS the agent's message, so the turn
can end on the call, and the answer arrives later as a new message.

- **`ask_user_buttons`** — 2–5 buttons.
- **`ask_user_select`** — a dropdown of 2–20 options, or, with
  `source: users` / `source: channels`, a picker fed by the workspace itself.
- **`open_form`** — a button that opens a modal collecting up to 15 fields at
  once. Its wording is the agent's to choose (`open_label`, e.g. "Report a bug";
  the default is "📝 Fill in…"). The button survives a closed modal (so it can be
  reopened) and is struck off its message once the form is submitted — the same
  on both platforms.
- **`open_screen`** — one of the engine's own panels (the same one its slash
  command opens). The engine renders it and answers every click, so what the
  user sees is always live.

The agent is told this once, in wording the engine generates from the
declaration rather than each tool describing it in its own words — which is what
let one of them go untold and answer with the widget *and* a message repeating
it. Two things follow, and they are worth knowing when writing a `SYSTEM.md`:

- **Say it in the tool's own text.** What the person reads is `open_form`'s
  `intro` and the `prompt` of `ask_user_buttons` / `ask_user_select`
  (`open_screen` has none — the engine renders the panel). A turn's own reply is
  delivered when the turn ends — that is, *after* the message the tool posted —
  so a lead-in written before the call lands underneath the thing it announces.
- **A message afterwards is allowed, and is the agent's call.** It should add
  what the posted message does not say. The engine posts whatever the agent
  writes; nothing is dropped.

Separately from what an agent asks, the engine itself posts a message for
every turn that ran tools — in a thread, above the reply; in a direct message
or a channel, in a thread under the message the turn answers — a live progress
message with the steps so far (Slack's own plan block), gone when the reply
comes, or settling into a button listing the calls (`TOOL_TRACE_AFTER`).
Nothing in a profile turns it on; see [tool-trace.md](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md).

### Form field types

One neutral vocabulary; each platform renders its own control. Nothing in an
agent's profile mentions Mattermost or Slack.

`password` masks the characters as they are typed, where the platform can. That
is all it does: the value still travels through the chat platform like any
other, so the field is about the person behind you, not about secrecy.

| `type` | Mattermost | Slack | The agent gets back |
|---|---|---|---|
| `text` / `textarea` | text / textarea | plain-text input (multiline for textarea) | the text |
| `number`, `email`, `url`, `tel` | text with that subtype | number / email / URL input (`tel` → plain text) | the text |
| `password` | text, masked while typing | *(no masked input — plain text)* | the text |
| `select` | dropdown | static select | the chosen option |
| `multiselect` | multi-select dropdown | multi static select | `a, b` |
| `radio` | radio group | radio buttons | the chosen option |
| `bool` | checkbox | one checkbox | `yes` / `no` |
| `user` / `users` | people picker (single / multi) | users select (single / multi) | `@name (id)` |
| `channel` / `channels` | channel picker (single / multi) | channels select (single / multi) | `~name (id)` |
| `date` | date picker | date picker | `YYYY-MM-DD` |
| `datetime` | datetime picker | datetime picker | ISO 8601 |
| `time` | *(no picker — a text field hinting HH:MM)* | time picker | `HH:MM` |
| `label` | folded into the modal's intro text | a text block | nothing — it's static text |

`select`, `multiselect` and `radio` require `options`; the pickers must not
carry any (the platform supplies them). Every field takes `optional`,
`placeholder` and `help_text` (a hint under the control).

Picker answers arrive as **name and id together** — the name is what the model
reasons about, the id is what it passes to another tool afterwards. If a lookup
fails, the raw id is shown rather than nothing.

**Mattermost server floors:** `multiselect` needs 11.0, `date`/`datetime` need
11.1 (the installer's co-deployed server is newer). On an older server the modal
refuses to open and the engine logs the field types it tried to use.

**Widgets in a message** are single-value by nature: buttons, a dropdown, or a
user/channel picker. Multi-select exists only inside a form — Mattermost's
message attachments have no such control.

## Skills

A skill is a `SKILL.md` capability package the agent reads on demand. Three ways
to name one in `runtime.skills`:

| Reference | Resolves to | Use for |
|---|---|---|
| `vocabulary-trainer` | `<profile>/skills/<name>` | a skill only this agent has |
| `registry:greek-tutor` | the shared library (`SKILLS_PATH`) | a skill several agents share, or one installed from a repository |
| `../shared/thing` | a path, relative to the profile | anything else on disk |

The library is what `impi skill` and `/skills` manage — installing, updating and
handing skills to agents. See **[skills.md](skills.md)**. To author one, see the
`support` agent's `skill-authoring` skill; the format is the
[Agent Skills](https://agentskills.io) standard (a `SKILL.md` with a `name` and
`description` in front matter, plus optional `scripts/`) — the same one Claude
Code and Hermes use, so their skills work here unchanged.

Skills are **toggleable per agent without editing `agent.yaml`** via the
`AGENTS_SKILLS__<AGENT>` environment variable (CSV of names): a set value replaces
the profile's list, empty disables all, unset keeps the profile's list. This is
how you turn a bundled agent's skills on or off.

## Budgets

`runtime.budget` bounds what an agent spends at the model, in tokens and in
the runtime's own dollar estimate (a price table, not a bill):

- **`tokens_per_turn`** is the runtime's to hold while the turn runs: as each
  of the model's messages ends its tokens are counted, at the budget the model
  is told once to stop calling tools and say what is done and what is left
  (a note like the one a long turn gets at `wrap_up_after`), and a quarter past it
  the turn is stopped — the person sees "This turn used more than its token
  budget and was stopped" (`over_budget`), and the next turn is told what
  this one did before it was cut. The count is checked between the model's
  messages: a tool in flight is not interrupted mid-call, and a turn that ends
  in one message is never stopped.
- **`tokens_per_day`**, **`usd_per_day`** bound the agent's calendar day, UTC,
  over everyone it answers; **`tokens_per_day_per_person`**,
  **`usd_per_day_per_person`** bound each person's day with it. These are held
  *before* a turn: the engine keeps a ledger of what every turn cost (the
  `usage` table, written as a turn ends — see [storage.md](storage.md)), reads
  the day's sum when a message arrives, and at or past a limit lets no turn run — the
  person is told, alone where the platform can, "This agent's budget for today
  is spent (N of M tokens); it answers again after 00:00 UTC" or "Your budget
  with this agent for today is spent…" (`budget_spent`); nothing is rendered,
  no process starts, and a scheduled run of the agent ends as `not_admitted`.
  A click on one of its widgets or forms — which would start a turn — is
  refused the same way, the widget left live; an approval or an answer inside
  a turn already running is not.
  A turn one agent hands another counts for the person behind the task and the
  agent that ran it. Telemetry says `BudgetHit` each time
  ([telemetry.md](https://github.com/impi-lab/crucible/blob/main/docs/telemetry.md)). An application with an admission rule of its
  own is asked after the budget admits ([building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md)).

Tokens are counted as the runtime reports them (input, output and cache
included in the total); the dollar figure is only as good as the runtime's
price table for the model, and 0 for a model it does not price — a dollar
budget on such a model is never spent.

## Directories agents share

Two agents that work on one thing — one that knows the people and one that
writes the code — need a place to hand files to each other that is not the
chat. `runtime.shared_dirs` names such places: lowercase names, each a
directory under the engine's `SHARED_DIRS_ROOT` (`{DATA_DIR}/shared` by
default), made by the engine, writable to every agent that names it at the
`conversation` and `agent` confinement levels, and told to the process as `AGENT_SHARED_DIR__<NAME>` (the
name upper-cased, hyphens as underscores): `shared_dirs: [crm-code]` gives the
process `$AGENT_SHARED_DIR__CRM_CODE`. An agent at `off` is not confined and
is told nothing: it reaches the root like any path. An agent that names a directory nobody
else does has a working directory of its own that outlives its conversations.
With agent containers the root is one volume mounted at `/app/shared` in the
engine and in every container whose agent names a directory, so a name means
one place everywhere. What goes there is the operator's to decide, with one
rule: every agent naming the directory reads all of it, whatever its model
and wherever that model runs, so nothing goes there that one of them may not
see — and an agent at `off`, or in a container on a kernel without Landlock,
reaches every directory under the root, not only its own. `impi doctor`
and the startup log list the directories and who shares each. Tell the agent
about its directory in `SYSTEM.md` or a skill, as for `$AGENT_FILES_DIR`.

## What the agent's process inherits

An agent's runtime is started with the environment the engine **grants** it,
not the environment the engine happens to hold — the difference is every chat
token and caller token in `conf/.env`. Three sources, in order:

- a base set every process gets: `PATH`, `HOME`, the user, locale and time
  zone, the proxy variables, the certificate bundles (`SSL_CERT_FILE`,
  `NODE_EXTRA_CA_CERTS`) and the runtime's own `PI_*` knobs;
- what the deployment names for every agent: `RUNTIME_ENV` (CSV) and every
  `RUNTIME_ENV__<AXIS>` key in the engine's environment — the browser overlay
  declares `BROWSER_CDP_URL` that way, the secret-store overlay
  `SECRET_BROKER_*`;
- what the profile names in `runtime.env` (a list of names, `*` allowed),
  replaceable from `.env` with `AGENTS_ENV__<AGENT>` exactly as
  `AGENTS_SKILLS__<AGENT>` replaces skills.

On top of that come the engine's own grants: the tool server's address and
token, the session id and its proof, `AGENT_NAME`, `AGENT_FILES_DIR`,
`AGENT_SHARED_DIR__<NAME>` for each directory the agent shares, and the
model settings (`LLM_*`) when a custom endpoint is configured. A skill that
reads a variable of its own from the engine's environment names it in
`runtime.env`, or the operator names it once in `RUNTIME_ENV`; otherwise the
skill sees it unset. A name or a family `PREFIX_*` (a literal prefix of three
characters or more, never one of the engine's own families such as `AGENTS_`,
`TOOL_` or `LLM_`). The value has to be in the engine's process environment —
a compose `environment:` entry or a `compose.d/` drop-in; a line in
`conf/.env` does not reach the agent. The bundled `support` agent is part of the engine and
inherits everything, because the engine's own CLI it runs needs the engine's
settings.

## Choosing a gateway

By default an agent runs on `GATEWAY` (Mattermost). Override per agent with
`AGENTS_GATEWAY__<AGENT>=slack`, `=ws` or `=http` — or several at once,
`=mattermost,slack` (the first is the default; see
[configuration.md](configuration.md), *One agent, several gateways*). A Slack agent needs Slack
tokens instead of a Mattermost token (see [configuration.md](configuration.md));
the engine appends Slack formatting rules to that agent's system prompt
automatically.

**Tables and charts.** An agent writes plain Markdown everywhere; what a
gateway draws of it is the gateway's. A Markdown table is drawn as a table on
Mattermost (natively) and on Slack (a `table` block with rich text cells and
the columns' alignment, up to 20 columns, 100 rows counting the header and
10 000 characters of cells; a larger one is flattened into a list). A chart is a markvis 2 block
([spec](https://markvis.js.org/spec.html)) — a fenced ```` ```chart ```` block
with header lines (`type: bar|line|area|pie`, `title`, `x`, `y`, optionally
`series` and `unit`), a blank line, and the data as CSV or a GFM table with a
header row, several series in long form (one row per x and series value):

    ```chart
    type: bar
    title: Revenue by quarter
    unit: USD k
    x: quarter
    y: revenue
    series: region

    quarter,region,revenue
    Q1,North,120
    Q1,South,95
    Q2,North,140
    Q2,South,110
    ```

Slack draws those four types with at most 12 series (a pie: 12 segments, its
first series), 20 x values, labels cut to 20 characters and the title to 50 —
two charts a message, a third starts another; a stacked layout is drawn
grouped, a gap in a series as zero. Any other type, or a chart past those
limits, is shown as its title and a table of the numbers; a block that is not
a chart as `_chart not drawn: E_…_` (the markvis error word) and the table —
the numbers are never lost. Mattermost shows a chart as its title and the
table; the http, ws and MCP gateways pass the Markdown through as written for
the program to draw. This is the agent's reply (`post_reply`): a message the
agent sends elsewhere with `send_message` gets the chart as a table on
Mattermost and goes as text on Slack. The Slack hint tells the agent the
format and the limits; nothing is asked of the profile. A post Slack refuses
as blocks is posted again as text, flattened, and the log says so; so is a
reply whose blocks could not be built. A `ws` agent talks to your own
programs over the engine's WebSocket hub, an `http` agent over a request/turn
API for programs that cannot hold a socket — neither has a per-agent token;
access is authorized by the callers' own tokens (see
[ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md), [http-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md)). Kinds mix
freely in one engine.

## Commands (slash commands / shortcuts)

An agent can also be invoked by a command — `/summarize` in a Mattermost thread,
or a `crux_*` message shortcut in Slack. It arrives as an ordinary message and
is answered in that conversation, so nothing needs enabling in `agent.yaml`:
just say what the command means in `SYSTEM.md` and register it on the
platform. (For a command whose result must stay private or be produced
deterministically, handle it beside the agent instead.) Full guide:
[commands.md](commands.md).

## Provisioning and applying

**Shortcut:** `impi agent add` (the CLI; in a deployment: the `impi agent add`
wrapper command) does all of the below in one go — with a Mattermost
system-admin token (`TOOL_CREATE_AGENT_ADMIN_TOKEN`) it creates the bot account
itself; without one it asks for a manually created bot token. `--runtime
claude`, `--runtime codex` or `--runtime antigravity` writes a profile for that runtime
(`runtime.kind`; on `antigravity` with `tools: [read, write]`; on `codex` with `system_prompt: append` and `tools:
[write]`), which then needs a sign-in of its own, `impi runtime login
<agent>`, or a key. In chat,
the bundled `support` agent can do the same via its `create_agent` tool
(`runtime` is a parameter of it). The manual steps:

1. **Create the bot account** on the platform and copy its token:
   - Mattermost: System Console → Integrations → Bot Accounts.
   - Slack: create an app with Socket Mode + a bot user. Beside the usual bot
     scopes (`chat:write`, the `*:history` of the conversations it reads,
     `users:read`, `commands`), the engine asks `conversations.info` of a
     direct message a slash command came from, to tell its own from another's
     — `im:read`. A bot that answers in channels subscribes to the
     `app_mention` event (scope `app_mentions:read`) and reads the thread it
     was mentioned in with `channels:history`/`groups:history`
     ([configuration.md](configuration.md#slack-gateway-socket-mode)). For the bot to be an
     agent in Slack's Agents panel — a working indicator and a Stop button
     while it works — the manifest needs `features.agent_view`, the scopes
     `assistant:write` and `chat:write`, and the events `message.im`,
     `app_home_opened`, `app_context_changed`, `agent_session_stopped` and
     `agent_session_title_changed` (`reaction_added` too, for reactions as
     commands) — and the engine `SLACK_AGENT_SESSIONS=true` (per agent
     `AGENTS_SLACK_AGENT_SESSIONS__<AGENT>`), so a turn marks its session
     `processing` (`suspended` while a confirmation card waits on the person). A session is a thread to Slack, and a message typed in the
     panel arrives at the top of the direct message: with `DM_REPLIES=thread`
     the answer goes into a thread under it and the status with it, the shape
     the panel expects; with `top` the answer stays at the top of the DM and
     Slack opens an empty thread under the message for the status and the Stop
     button alone. Without `SLACK_AGENT_SESSIONS` the panel shows a plain chat.
     The engine takes all of the events; the Stop button ends the turn as
     `/stop` does ([commands.md](commands.md#stopping-a-turn)).
2. **Add the token** to the engine `.env`, keyed by the upper-cased agent name
   (`-`→`_`):
   - Mattermost: `AGENTS_MM_TOKEN__<NAME>`.
   - Slack: `AGENTS_SLACK_BOT_TOKEN__<NAME>` + `AGENTS_SLACK_APP_TOKEN__<NAME>`
     and `AGENTS_GATEWAY__<NAME>=slack`.
3. **Apply:**
   - A **new** agent appears only after an engine **restart** (agents are
     enumerated at startup). A `claude`, `codex` or `antigravity` agent answers once it is signed in
     (`impi runtime login <agent>`) or given a key; until then it is up, and
     the start-up report and `impi health` say what is missing.
   - **Editing** an existing agent (`agent.yaml`, `SYSTEM.md`, skills) applies with
     a **reload** — `make reload` (re-reads profiles, drops idle sessions;
     conversation memory survives).
   - To try a prompt or a skill from a terminal, without the chat round-trip:
     `impi escape <agent>` starts the same profile on the host — the engine's
     own tools excepted (see [installation.md](installation.md#impi-escape-an-agents-pi-in-your-terminal)).

An agent is present only if its token is set; a tokenless profile is skipped.

## Engine-owned vs. user agents

- **User agents** live under `AGENTS_PATH` — yours to create and edit.
- **Engine-owned agents** ship with `impi` (bundled in the package) and are
  privileged. The `support` agent is the first: it builds/maintains other agents
  and helps diagnose the engine. It is present only if `AGENTS_MM_TOKEN__SUPPORT`
  is set, and its provider/model come from `SUPPORT_PROVIDER`/`SUPPORT_MODEL`
  (falling back to the engine default). Because its `agent.yaml` lives inside the
  package, toggle its skills with `AGENTS_SKILLS__SUPPORT` rather than editing it.

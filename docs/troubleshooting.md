# Troubleshooting

Task-oriented fixes for common issues. Start with the logs: run in the foreground
(`make run`) or check `data/logs/engine.log` (`make run-bg`); raise detail with
`LOG_LEVEL=DEBUG`. The engine logs a one-line summary per turn and names any agent
it skips and why.

## No agents start

The engine raises "No agents with a gateway token — nothing to run" when nothing
was built. Check, in order:

- **`AGENTS_PATH`** points at a directory that contains `agents/<name>/agent.yaml`.
- **A token is set** for at least one agent. An agent is present only if its token
  is set: `AGENTS_MM_TOKEN__<NAME>` (or the Slack pair), with the default agent
  (`AGENT_NAME`) falling back to `MATTERMOST_TOKEN`. A tokenless profile is skipped
  (logged).
- **`AGENTS_ENABLED`** — if set, only the listed names run. Empty = all found.
- For the bundled `support` agent, set `AGENTS_MM_TOKEN__SUPPORT`.

## "SYSTEM.md is at …/.pi/SYSTEM.md; it lives beside agent.yaml now"

A profile from before v0.62.0. The personality and the agent's own skills moved
out of `.pi/` to the profile root: move `.pi/SYSTEM.md` to `SYSTEM.md` and each
`.pi/skills/<name>` to `skills/<name>` (`.pi/` keeps `pi`'s own files —
`settings.json`, a permission policy). The engine refuses the profile until
then, naming the file and where to put it; a profile with no `SYSTEM.md` at all
is refused too ("the agent's personality is missing") — it used to run on
`pi`'s own coding prompt without a word. A skill listed as a path
(`skills: [.pi/skills/hello]`) is not checked: write the bare name (`hello`).

## `pi` not found / turns fail immediately

`pi` must be on `PATH` (`npm i -g @earendil-works/pi-coding-agent`, needs Node), or
point `PI_BIN` at it. Verify with `pi --help`. If turns start but the model errors,
it's usually authentication — see below.

## A `claude` agent does not start, is not signed in, or fails every turn

An agent with `runtime.kind: claude` runs on Claude Code through its ACP adapter
([runtime-notes.md](runtime-notes.md#claude-code-acp)). In order of appearance:

- `runtime claude: claude-agent-acp is not installed, or not on PATH
  (CLAUDE_ACP_BIN) — <agents> will not answer` — the engine image ships the
  adapter; a source checkout needs it (`npm i -g
  @agentclientprotocol/claude-agent-acp`), or `CLAUDE_ACP_BIN` pointed at it.
- `agent <name>: runtime.loop_guard is not available on this runtime` (or
  `fallback_models`, `models`, `budget.tokens_per_turn`, `thinking 'off'`,
  `runtime.provider 'openai-codex': this runtime calls anthropic alone`) at
  start — the profile asks for what this runtime has not; the agent is not
  started, the others are. Take the setting out (a reload keeps the running
  config, a restart picks the agent up).
- `<name> is not signed in — run: impi runtime login <name>` in the start-up
  report and `impi health` — the agent is up and every turn fails: the engine
  log says `agent <name> is not logged in on its runtime: log its account in,
  or hand it a key` (under `agent run failed for <session>`), and the person
  reads "The runtime that answers for me is not reachable, so nothing ran".
  Sign it in ([runtime-notes.md](runtime-notes.md#signing-in)), or give it a
  key (`LLM_API_KEY`, or `AGENTS_LLM_API_KEY__<NAME>`); the report then says
  `<name>: a Claude subscription (<tier>)` or `<name>: an API key`.
- `<name>: whether it is signed in could not be read: <error>` — the probe
  (`claude auth status`, the CLI beside the adapter) failed or timed out;
  check `CLAUDE_ACP_BIN` and that the image is the engine's own.
- `<name> runs on pi; pi signs in once for every agent` from `impi runtime
  login` — the command is for `claude` agents; pi's login is `impi login`.
- `agent <name> is not started: it runs on claude, which cannot run in a
  container of its own yet — take its AGENTS_HOST_TOKEN__* away or set
  runtime.kind: pi` at start — the other agents start all the same — and
  `impi agent sync` notes `<name>: runs on claude, in the engine's process —
  no container of its own yet`; `impi escape` answers `a terminal session is
  pi's alone`. All three are the same fact: a `claude` agent runs in the
  engine's process for now. The token is what `impi agent sync` wrote when the
  agent had a container on pi; nothing removes it when the agent moves.

## An `antigravity` agent does not start, is not signed in, or fails every turn

An agent with `runtime.kind: antigravity` runs on Google's Antigravity CLI
([runtime-notes.md](runtime-notes.md#antigravity-acp)).

- `runtime antigravity: agy is not installed, or not on PATH (ANTIGRAVITY_BIN) —
  <agents> will not answer` — the engine image has it only when built with it:
  set `WITH_ANTIGRAVITY=1` in `compose.env` and run `impi rebuild`
  ([installation.md](installation.md#antigravity-in-the-image)). A source
  checkout needs `agy` on `PATH`, or `ANTIGRAVITY_BIN` pointed at it.
- `runtime.tools 'bash' has no tool on this runtime: the engine keeps
  Antigravity's shell off …`, `skills need 'read' in runtime.tools on this
  runtime …`, `runtime.system_prompt 'append' is not available on this runtime
  …` — the profile asks for what it cannot do; the message says what to change.
- `<name> is not signed in — run: impi runtime login <name> …` — sign it in, or
  hand it a Gemini API key.
- `the runtime refused model '<name>'` or `the runtime refused thought_level
  '<level>'` — `agy models` lists the names; each model has its own levels.
- `the runtime did not take the agent it was given (…); it would have run its
  own, with every tool it has` — the engine refused the session. Seen with a
  version of `agy` other than the pinned one: go back to that one. `(it listed
  no commands to tell by)` can also be a start that took too long: try again.
- `agent <name>: session <id> was not deleted: …` — a copy of a conversation
  stays in the agent's home; nothing else depends on it, and it can be removed
  by hand (`agy conversations clean --yes <id>`, with that home as `HOME`).
- It has no container and no `impi escape`, as a `claude` agent has none.
- `the model call failed: …` — Google's own words: a quota, a key it does not
  take, a filter.

## A `codex` agent does not start, is not signed in, or fails every turn

An agent with `runtime.kind: codex` runs on OpenAI's Codex through its ACP
adapter ([runtime-notes.md](runtime-notes.md#codex-acp)). What the `claude`
section above says of a container and of `impi escape` holds here too, with
`codex` in the messages. Beside that:

- `runtime codex: codex-acp is not installed, or not on PATH (CODEX_ACP_BIN)
  — <agents> will not answer` — the engine image ships the adapter (with the
  Codex CLI beside it); a source checkout needs it (`npm i -g
  @agentclientprotocol/codex-acp`), or `CODEX_ACP_BIN` pointed at it.
- At start, the agent not started: `runtime.system_prompt 'override' is not
  available on this runtime: … (set system_prompt: append)`; `runtime.tools
  'read' has no tool on this runtime: Codex reads and searches files through
  its shell, which the engine keeps off (its built-ins here: edit, write,
  web_search)` (the same for `bash`, `grep`, `find`, `ls`); `runtime.tools
  'web_fetch' has no tool on this runtime: Codex has no tool that fetches a
  page; its web search (web_search) reaches the web at OpenAI's side`;
  `runtime.tools 'ask_user_confirm' has no tool on this runtime: Codex's own
  question tool is not one the engine maps to it, and the forms it puts are
  declined`; `runtime.provider '…': this runtime calls openai
  alone`; and the refusals a `claude` profile gets (`loop_guard`,
  `fallback_models`, `models`, `budget.tokens_per_turn`, `thinking 'off'`).
  Fix the profile; a restart picks the agent up.
- `<name> is not signed in — run: impi runtime login <name> (or hand it a
  key: LLM_API_KEY, or AGENTS_LLM_API_KEY__<NAME>)` — every turn fails with
  `agent <name> is not logged in on its runtime: log its account in, or hand
  it a key`. Sign it in ([runtime-notes.md](runtime-notes.md#signing-in-to-codex)):
  in the container `impi runtime login` prints a URL and a code to type
  there; a ChatGPT account may need device-code login turned on in its
  security settings first. Or hand it a key; the report then says `<name>: a
  ChatGPT sign-in` or `<name>: an API key`.
- `<name>: whether it is signed in could not be read: <error>` — the probe
  (`codex login status`, the Codex CLI beside `codex-acp`) failed or timed
  out; check `CODEX_ACP_BIN` and that the image is the engine's own.
- `<name> has both a ChatGPT sign-in and a key: codex uses the sign-in and
  never the key — remove one of the two` — a key set for this agent (or
  `LLM_API_KEY` for every agent) does nothing while the sign-in is there.
  Remove the key, or the sign-in (`auth.json` in the agent's
  `{DATA_DIR}/homes/<name>/codex/`).
- `<name> holds a key it signed in with earlier, but none is handed to it now:
  the stored key is dropped at its next start — …` — Codex stored a key it
  was once handed; the engine removes it before every start so a withdrawn
  key stops working. Hand it a key again, or sign it in.
- The person reads `I stopped here: "Edit files" is not something this agent
  is allowed to do.` and the log says `the runtime gave the turn up after a
  refused tool use (I stopped here: "Edit files" is not something this agent
  is allowed to do.)` — the model tried to write and the profile's
  `tools` names neither `edit` nor `write`; Codex ends the turn there. Add
  one if the agent is to change files. `I stopped here: "Edit files" was
  declined.` (or `nobody answered whether …`, `… there was nobody to ask`,
  `… nobody waits on this turn`) is `runtime.confirm`: a person was asked
  about the patch and did not say yes ([A built-in waits for a yes, or is
  refused](#a-built-in-waits-for-a-yes-or-is-refused-runtimeconfirm)).
- `tool apply_patch names a file in the runtime's own home; refused` — the
  model tried to write into the agent's `CODEX_HOME`; refused on every
  runtime, whatever the allowlist says. `… changes files without naming one;
  refused` — a write whose request named no file, so it could not be checked
  against the home; refused the same way.

## Model / provider errors

`pi` owns the model connection. Either:

- a **subscription login** (`pi` authenticates itself; leave `LLM_*` empty), or
- a **custom endpoint** (`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`).

Confirm the agent's `provider`/`model` resolve to something the backend accepts
(see [runtime-notes.md](runtime-notes.md)). An agent that omits them inherits
`DEFAULT_PROVIDER`/`DEFAULT_MODEL`. A provider needs a model: `DEFAULT_PROVIDER
is set (…) but DEFAULT_MODEL is not` stops the engine at start, and
`runtime.provider is set (…) but runtime.model is not` stops it too — one such
`agent.yaml` is enough — or refuses a reload ("profile reload failed; keeping
running config"). Set the model, or clear the provider. The `azure` provider
was called `azure-openai-responses` before `pi` 1.0.3: rename it in the
settings, `models.json` and `auth.json` (or log in again).

"This conversation was given a model the agent may not run" (notice code
`model_not_allowed`) means the application entitled the conversation to a
model the agent's `runtime.models` does not list — or to one on the person's
own account (`credential: connection:<provider>`) while the model proxy is off
(`MODEL_PROXY_ENABLED`). Nothing ran; list the model in `agent.yaml`, or turn
the proxy on with `MODEL_PROXY_URL__<PROVIDER>` set
([connections.md](connections.md) "A model on the person's account"). A model
on a person's account whose turn ends with a 401 from the proxy is the person
having no account there — the proxy's body says `<provider> is not connected
for this person` — or the provider refusing their token, which the engine log
notes as `model proxy: <provider> refused the person's token … connection
forgotten`; either way the turn is flagged `connection_wanted:<provider>` for
the application's Connect button.

"The model's service is not answering right now" (notice code
`model_unavailable`) means the provider or the gateway in front of it answered
with a 5xx, or could not be reached at all: the request was fine and nothing
in the deployment broke. The engine log has the provider's own words on the
`pi LLM error:` line. If it persists, check the endpoint (`LLM_BASE_URL`) or the
provider's status page, not the agent.

Three more sentences the engine says about a turn, each with a notice code
and the `agent.yaml` key behind it:

- "This turn ran past its time limit and was stopped" (`timeout`) — the turn's
  active time hit `runtime.timeout` (waiting on a person does not count). The
  next turn's prompt is told which tool calls the stopped turn finished and
  which was still running without a result, so the model does not repeat a
  call that may have taken effect. `runtime.wrap_up_after` tells a long turn,
  once, to round off before the limit.
- A turn that calls the same tool over and over, or runs dozens of calls to no
  end: `runtime.loop_guard` in the agent's `agent.yaml` refuses a repeated
  call, a repeated answer and a turn past its budget of calls, with a word to
  the model each time (`loop guard: … refused: …` in the log). Off by
  default; see "Loop guard" in [creating-agents.md](creating-agents.md).
- A person is told to sign in and the agent does nothing else (notice code
  `not_admitted`, seen by that person alone) — the application's admission
  rule did not let the turn run; not the engine's doing, and not a failure. A
  scheduled run of such an agent ends as `not_admitted` for the same reason.
- "This turn used more than its token budget and was stopped" (`over_budget`)
  — `runtime.budget.tokens_per_turn`: the model was told to round off at the
  budget and went a quarter past it; the log says `pi turn spent N tokens
  against a budget of M; aborting`. Raise the budget, or ask in smaller steps.
- "This agent's budget for today is spent" / "Your budget with this agent for
  today is spent" (`budget_spent`) — a daily rule of `runtime.budget`; nothing
  ran, and the day turns at 00:00 UTC. The log names the rule and the person.
- "The model stopped responding in the middle of this turn, so I stopped it"
  (`stalled`) — no text, reasoning or tool activity for `runtime.idle_timeout`
  seconds (120 by default; not counted while a tool runs or a card is up); the
  log says `pi reported nothing for Ns; aborting the stalled turn`. A hang,
  not long work: raising `timeout` would not have helped. The fallback models
  do not take over from it unless the runtime's own request timeout
  (`httpIdleTimeoutMs`, 300 s unless set) comes first — `impi doctor` warns
  when an agent's `idle_timeout` is the shorter of the two
  ([creating-agents.md](creating-agents.md)).
- "I thought about it but produced no answer — please try rephrasing" /
  "I looked things up but came back without an answer — please ask again"
  (`empty_answer`) — the model ended the turn with no text: the first when it
  called nothing, the second when it called tools, none of which puts anything
  in front of a person (a search, a read), and wrote nothing after. The turn
  ends `empty`. A model or prompt matter, not an engine fault; the tool trace
  shows what it called.
- "That answer hit the model's length limit" / "hit its length limit before it
  had answered" (`truncated`) — the model's output limit went on reasoning or
  on a long answer. Lower `runtime.thinking`, or ask for a shorter answer.

An agent with `runtime.fallback_models` moves on to them before it shows that
notice. Which model answered a turn is on its `pi turn: … model=` line in the
engine log, and a switch is a `fallback:` line of its own — in the engine log,
or for an agent in a container of its own in `impi agent logs <agent>` (as
`runtime stderr: fallback: …`). `impi doctor` (`impi health` in a source
checkout) names a fallback model whose provider has no login or definition
where the agent runs.

## "pi process exited unexpectedly"

The `pi` subprocess died mid-turn. The error now carries the **exit code and
the last stderr lines** — read them, they name the actual cause. Typical ones:

- a custom endpoint that is down or misconfigured (`Invalid URL` — check
  `models.json` in pi's home, `~/.impi/pi/agent/` on the host of a deployment; note `baseUrl` does NOT interpolate `$VARS`, see
  [runtime-notes.md](runtime-notes.md));
- a provider/model that doesn't exist for the backend (`pi --list-models` with
  the same env shows what pi actually sees);
- a missing `models.json` when the setup expects a custom provider.

To reproduce outside the engine: in an installed deployment,
`impi escape <agent> -- "ping"` starts that agent's pi on the host with the
same model settings; in a checkout, run
`pi --provider <p> --model <m> -p "ping"` by hand with the same environment.

## "runtime host is not reachable" / "refused the spawn"

Only in a deployment with [a container per agent](agent-containers.md). Nothing
started, and the fix is a deployment one rather than a model one:

- **not reachable** — that agent's container is down. `impi agent logs <agent>`,
  then `impi start`.
- **refused the connection** — the token the engine holds and the one the
  container holds are different. `impi agent sync` rewrites both from one value.
- **protocol N, the engine speaks M** — a half-finished update: the engine is
  on the new release and an agent's container on the old one. `impi update`
  rebuilds and recreates both; if an update was interrupted, `impi agent sync`
  finishes the agents' half.
- **an agent runs in the engine although the axis is on** — no
  `AGENTS_HOST_TOKEN__<AGENT>`, which means it was never synced. The engine
  names such agents at boot.
- **keeps no memory it can be asked about — its image is older than the
  engine's** — from `impi sessions` or a reset: the container's host predates
  the requests that list and forget a conversation's memory. `impi agent sync`
  rebuilds it. Until then `impi sessions list` says `memory=unknown` for that
  agent, `impi sessions delete` keeps the conversation, and the retention
  sweep keeps it, and the agent's other conversations, for the next start.
- **the agents' profiles cannot be read** — from `impi sessions delete` or
  `purge-idle`: an `agent.yaml` does not parse, or `AGENTS_PATH` is wrong. The
  command goes on and forgets each conversation's memory as files under
  `{DATA_DIR}/sessions`; a `claude`, `codex` or `antigravity` agent's adapter session and memory kept
  in an agent's own container are left. Fix the profile and run it again to
  have those forgotten too.

## The model says a tool was denied / "blocked by security policy"

On a `claude` agent this is the engine's allowlist: the adapter asks the engine
before each call Claude Code would ask a person about, and the log says `agent <name>: tool <tool>: reject_once` for
a tool `runtime.tools` does not name (Claude Code's name for a built-in —
`Bash`, `Read`, …). Add the engine's name for it (`bash`, `read`, …). A
`codex` agent's refused write ends its turn instead (the `codex` section
above). The rest of this section is about pi.

The agent answers that it is not allowed to use its tools, or logs show
`User denied tool '<name>'`. That denial comes from **pi's permission system**,
not from the engine (the engine's own gate is the `--tools` allowlist). On a
headless bot a permission "ask" cannot be answered by a human, so it resolves
to a denial. Check, in order:

1. **Local pi config**: a third-party permissions module/extension in
   `settings.json` in pi's home (`~/.impi/pi/agent/` on the host of a
   deployment) applies to every pi the engine spawns (not to
   agents in containers of their own: those see only the credential) — remove
   it for headless use, or add a per-agent allow policy (next item).
2. **Per-agent policy**: ship `.pi/agent/pi-permissions.jsonc` inside the
   agent's profile dir allowing exactly its tools.
3. **pi version drift**: behavior differs across pi versions — align the local
   `pi --version` with the version the engine was verified against
   (see [runtime-notes.md](runtime-notes.md)).

## A built-in waits for a yes, or is refused (`runtime.confirm`)

A built-in named in the profile's `runtime.confirm` puts a card up before
each call the runtime asks about — on `pi` every call, on `antigravity` every `read`, `edit` and
`write`, on `codex` every
patch, on `claude` the calls Claude Code itself would ask about
([creating-agents.md](creating-agents.md#asking-before-a-built-in-runs-runtimeconfirm)).
The log says `agent <name>: tool <tool>: asked, <outcome>` (`claude`,
`codex`) or `built-in <tool> of agent <name>: asked, <outcome>` (pi), the
outcome one of `allowed`, `denied`, `unanswered`, `no_approver`,
`nobody_waits`.

- The agent is refused at start with `runtime.confirm '<name>' is not a
  built-in tool of this runtime …` — the name is a typed tool (which asks by
  its own declaration) or a built-in this runtime does not have (Codex has
  `edit`, `write`, `web_search`). The profile fails to load on `runtime.confirm
  names '<name>', which runtime.tools does not …` — add it to `tools` too.
- The agent is refused at start with `runtime.confirm '<name>' is never asked
  about on this runtime: …` — the runtime runs that built-in without asking
  the engine, so no card could stand before it: `web_search` on `antigravity` and `codex`
  (Codex runs its web search at OpenAI's side), `ask_user_confirm` on
  `claude` (the question reaches the person as a form). Take it out of
  `confirm`, or out of `tools`. Until then the agent does not start (the
  reason is in `impi health` too), and a reload keeps the profile that ran.
- `agent <name>: tool <tool>: the runtime offers no way to allow it once;
  refused unasked` (any runtime but `pi`) — the adapter's permission request had
  no "allow once" option; a person's yes is never answered "always", so the
  call was refused and the turn ends with `I stopped here: "<title>" needs a
  person's yes, and the runtime offered no way to allow it just once.`
- The log says `built-in <tool> of agent <name>: conversation <id> is on
  gateway <gateway>, which carries no card; refused` — the turn runs on a
  gateway that puts no card up (a task another agent handed over, an MCP
  client); nobody was asked and no window was read. On pi the model reads
  `tool error: cannot be confirmed here: there is nobody to ask`; on `claude`
  and `codex` the turn ends with `I stopped here: "<title>" needs a person's
  yes, and there was nobody to ask.`
- Every call is refused and nobody was asked — on pi the model reads
  `tool error: cannot be confirmed here` and the log warns `built-in <tool> of
  agent <name> needs a confirmation and there is nobody to ask`: interactivity
  is off (`INTEGRATIONS_ENABLED=false`). Unlike a confirmed typed tool, the
  built-in stays in the agent's list. `tool error: <tool> cannot be confirmed
  here: there is no tool server to ask` — the engine's tools are off
  (`TOOL_ENABLED=false`).
- `agent <name> asked about built-in <tool>, which its profile does not ask
  about; refused` — the confirm route was called for a tool the profile does
  not name (a process started before the profile changed, or something else
  holding the agent's token); nothing was asked, and the caller read
  `forbidden`.
- On `claude` some calls of a confirmed tool run without a card: only the
  calls Claude Code itself would ask about wait — a shell command it judges
  read-only (`ls`, `cat`, `git status`), a read or search inside the agent's
  working folder and a fetch from a host it preapproves run without the
  engine being asked; an edit or write, a command that is not read-only and a
  read outside the working folder do wait.
- `agent <name>: tool <tool>: the turn was stopped while a person was asked;
  cancelled` — someone stopped the turn while the card was up; the card was
  withdrawn.

## The agent wrote without asking, or a card never came (`runtime.session_control`)

A `claude` or `codex` agent with `runtime.session_control: true` can be put
by a client in one of the runtime's modes that does not ask the engine —
`acceptEdits`, `auto`, `bypassPermissions` on `claude`; `workspace-write`,
`agent`, `agent-full-access` on `codex`. In such a mode the runtime runs its
built-ins without a permission request: `runtime.confirm` and the refusals
of a write into the home or of one naming no file stand before none of them,
only confinement does — and on `codex` the allowlist neither, for writes:
its patch tool is always there, so an agent allowed neither `edit` nor
`write` writes all the same (a `claude` session has only the built-ins
`runtime.tools` names, in every mode)
([creating-agents.md](creating-agents.md#what-turning-it-on-costs)). Look in
the engine log for the WARNING:

```
agent <name>: conversation <id> is in mode '<mode>' (<how>), in which the runtime does not ask the engine before it acts: …
```

`<how>` says how it got there: `chosen by a client` (a `set_mode` frame, a
`POST …/mode`), `restored in a new process` (a client chose it earlier; the
mode is remembered for the conversation and put back after a reap, a reload or
a restart) or `the runtime's own change`. The `<id>` is the runtime session
id, `<agent>--<conversation>`: the conversation is the part after `--`, as
`impi sessions list` shows it (an id the engine had to clean of other
characters carries a digest after it — look it up in that list). An INFO line
`agent <name>: conversation <id> put in mode '<mode>' by a client` (or `put
back in mode …`) comes beside it.

- To put the conversation back: a client sets an asking mode (`default` on
  `claude`, `read-only` on `codex`), or reset the conversation (`impi sessions
  delete <agent> <conversation>`), which forgets the remembered mode. The
  process the engine has live for the conversation keeps the mode until it
  ends: a turn running meanwhile finishes in it, and the idle process is
  ended by the conversation's next turn (the engine finds no record of the
  conversation and starts over) — or sooner by `impi reload` or the idle
  reaper.
- To stop it for the agent: take `session_control` out of `agent.yaml` and
  reload. Each conversation's process restarts at its next turn in the mode
  that asks; a remembered mode is not put back while the setting is off.
- `agent <name>: conversation <id> was in mode '<mode>', which the runtime no
  longer offers; it stays in '<current>'` or `… could not be put back in mode
  '<mode>' (…); it stays in '<current>'` (WARNING) — the remembered mode was
  not restored; the session runs in the mode it opened in.
- `agent <name>: mode '<mode>' of conversation <id> was not noted (…); a later
  process starts without it` (WARNING) — the store refused the write; the
  session is in the mode, the next process will not be.

## A `/command` from a chat did nothing

With `runtime.session_control` on, a person's message that starts with `/`
goes to a `claude`, `codex` or `antigravity` agent as the runtime's command — but only if
it reaches the engine. Slack and Mattermost take such a message as their own
slash command: one they do not know they answer themselves and never
deliver, and `/status` may be the
platform's own. Nothing about it is in the engine log, because nothing
arrived. A command reaches the agent from a chat only where the platform
delivers the text; from a ws service or an http caller it always does. A
`/` the engine sees but does not hand on reaches the model as text: one in a
batch of several messages, one with a file, an engine command or a
reaction's command, a message from another agent, the conversation's first
message (or the first after the runtime lost its memory of it) — and every
one with the setting off; a scheduled `prompt` task starting with `/` is
refused. The engine log says `agent turn for <session> hands the runtime
its own command '/<name>'` when one was handed on.

## A `claude` or `codex` conversation forgot its runtime context once after upgrading

Up to v0.71 the engine noted which runtime session a `claude` or `codex`
conversation is in a file,
`{DATA_DIR}/sessions/<agent>/<conversation>/acp-session.json`. From v0.72.0
the note is in the store, on the conversation's record, and the file is no
longer read: each ongoing conversation starts a fresh session of the runtime
once, at its first turn after the upgrade. Its history in the chat is
replayed as for a new conversation, so the agent knows what was said there,
not what its tools did. Nothing to fix; it happens once. The runtime's
transcript of the old session stays in the agent's home
(`{DATA_DIR}/homes/<agent>/<runtime>/`): no note names it any more, so
nothing the engine does — a reset, the retention sweep, `impi sessions
delete` — deletes it. Remove it by hand if it should go (the old
`acp-session.json`, while it is still there, names its id). A conversation
forgetting its runtime context every turn is something else: a store note
that cannot be written is a WARNING (`agent <name>: session <id> of
conversation <id> was not noted (…); a later process starts afresh`), and a
lost or switched inventory starts every such conversation afresh once as
well ([storage.md](storage.md)).

## A reaction does nothing

An emoji on a message runs a command only when that agent's own map names it
(`AGENTS_REACTION_COMMANDS__<AGENT>`; the global `REACTION_COMMANDS` is the
default agent's), interactivity is on, and the reaction is a person's — an
agent's or a bot's never counts. On Slack the app also needs the
`reactions:read` scope and the `reaction_added` event subscription. The engine
log says `reaction :<emoji>: by <user> in <conversation> runs /<command> for
<agent>` when it worked; see
[commands.md](commands.md#reactions-as-commands).

## Widget/form clicks do nothing

Clicks reach the engine through the interactions receiver. For a **Slack** agent
this is the socket — no networking to configure. For **Mattermost**, the server
must be able to POST back to the receiver:

- The receiver binds `INTEGRATIONS_HOST` (default `0.0.0.0`) on `INTEGRATIONS_PORT`
  (default `8423`).
- `INTEGRATIONS_PUBLIC_URL` is the URL Mattermost calls back to. The default,
  `http://host.containers.internal:{port}`, works when Mattermost runs in a
  container that can route to the host by that name. If it can't, set
  `INTEGRATIONS_PUBLIC_URL=auto` (the engine detects the host LAN IP at startup) or
  a fixed `http://IP:port`.
- Mattermost blocks outbound calls to internal addresses by default — add the
  receiver's subnet to **`AllowedUntrustedInternalConnections`** in the Mattermost
  config.

Confirm `INTEGRATIONS_ENABLED=true`.

- **A click or a slash command answers 403, and the log says `not on the
  receiver's secret path`** — the receiver lives under `INTEGRATIONS_SECRET`
  and the URL the platform holds does not have it: the command was registered
  before the secret existed or changed, or the card was posted before. Re-register
  the command with the URL `impi doctor` prints; cards posted before the change
  stay dead. The broker's receiver has the same rule with `WARD_CALLBACK_SECRET`.

**The modal never opens on Mattermost.** The log carries
`Mattermost refused the dialog (field types: …)`. Usually the server is older
than a control the form uses: `multiselect` needs **11.0**, `date`/`datetime`
need **11.1** (see the type table in
[creating-agents.md](creating-agents.md)). Drop those types or upgrade the
server. The co-deployed Mattermost is new enough.

Related Slack failure: `ui bridge: failed to post widget (...)` in the log —
posting interactive components needs **Interactivity enabled** on the Slack app
(and the usual bot scopes); the log message includes the Slack error code. A
widget-free bot (read-only Q&A, no `ask_user_*`/forms) can simply set
`INTEGRATIONS_ENABLED=false` — then interactive runtime requests are declined
locally instead of attempting a post.

## A ws service's hello, folder or click is refused

A ws service is told why in an `error` frame with a `code`
([ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md)):

- `protocol` — a `hello` with another protocol number than 2, or `features`
  that are not a list of strings; or `subscribe`/`action` on a connection
  whose hello was not granted `turns` (a connection that did not open with
  `hello` speaks protocol 1, even if the service spoke 2 before).
- `cwd_not_allowed` — the message named a `cwd` and the service has no
  `WS_SERVICE_ROOTS__<NAME>`; `cwd_refused` — the folder is not absolute,
  does not exist, is not a directory, or is outside the roots once links are
  resolved. The message was not delivered. An http caller gets the same as
  `403 cwd_not_allowed` / `422 cwd_refused` (`HTTP_CALLER_ROOTS__<NAME>`).
- `not_found` on an `action` — the card was answered, retired or its turn is
  over; `not_available` — a form, or the engine runs with interactivity off.
- On a `set_mode` frame: `session_control_off` — the agent's profile does not
  set `runtime.session_control: true`; `no_session` — no live session of the
  conversation on this engine: run a turn first (a session live on another
  replica answers the same); `unknown_mode` — the runtime does not offer that
  mode in this session (the `session_modes` event lists those it does);
  `mode_not_set` — the runtime refused. An http caller gets `409`, `409`,
  `422` and `502` with the same codes.
- The connection closed with code 1013 — the service read too slowly and an
  event found its outbox full (1000 frames); reconnect, say `hello`, and
  `subscribe` from the last `seq` seen. Deltas and tool output are dropped
  first (the log says `ws service <name> reads too slowly: deltas and tool
  output are dropped …` once per connection).
- No `delta` frames although the hello asked for them — the hello's answer
  lists what was granted: deltas need `turns` beside them and the operator's
  `WS_SERVICE_DELTAS__<NAME>`. The log says `ws service <name>: protocol 2,
  features …` at every hello. Thoughts come only from a model that shows its
  reasoning.
- No `tool_output` frames although the hello asked for them — the feature
  needs `turns` beside it and `WS_SERVICE_TOOL_OUTPUT__<NAME>=true`; it
  carries only the runtime's built-in tools (none for the engine's typed
  tools), and nothing while the service is away.

## A chart came as a table in Slack, or a reply was posted as text

A Slack reply is posted as blocks: a Markdown table as a table, a
```` ```chart ```` block as Slack's chart when it is `bar`, `line`, `area` or
`pie` within what Slack draws (at most 12 series or pie segments, 20 x values).
A chart shown as its title and a table is a type Slack does not draw or one past
those limits; one shown under `_chart not drawn: E_…_` is a block that broke the
markvis format, the word saying how (`E_UNKNOWN_TYPE`, `E_BAD_NUMBER`,
`E_EXTRA_COLUMN`…). A table of more than 20 columns, 100 rows counting the
header or 10 000 characters is flattened into a list. None of it loses the
numbers.

A reply posted as text has one of two causes, each a bug to report:

- Slack refused the blocks (`invalid_blocks`): the post goes again as text
  and the log says `slack: refused the reply's blocks (…); posting that part
  as text`. Report the refused block.
- The engine could not build the blocks: the whole reply goes as text and
  the log says `slack: the reply's blocks could not be built; posting as
  text`, with a traceback. Report the traceback and the reply's text.

Details: [creating-agents.md](creating-agents.md) "Tables and charts".

## A tool isn't available to an agent

- The agent must **name the tool** in `runtime.tools` — it's an allowlist.
- A typed tool is **dropped** (and logged) when none of the agent's gateways or
  its config has a capability it requires — e.g. channel-admin tools on a Slack
  agent, widget/form tools when `INTEGRATIONS_ENABLED=false` or on the `http`
  gateway, and any tool that needs confirming (`create_agent`, `install_skill`,
  `remove_skill`) when interactivity is off — there is nobody to confirm it.
  Check the startup log for "tool … not advertised".
- An `mcp__<server>__…` tool is missing when the server has no snapshot, when
  its tools were **withdrawn** (`ERROR mcp <server>: its tools differ from the
  reviewed snapshot`, at start or at a later recheck — review, `impi mcp
  refresh <server>`, `impi reload`), or when a confirmed tool has nobody to
  confirm it. `impi mcp
  list` and `impi mcp show <server>` say what is pinned; [mcp.md](mcp.md).
  On a server that lists its tools to a person (`list_as: person`) a tool is
  also missing for a person the server does not list it to — each
  conversation has its person's tools, and the agent says why it has none
  (not connected, a shared conversation, no answer from the server) — and for
  everybody while it is not pinned as listed (`mcp <server>: lists a person
  <tool>, which is not pinned…` in the log): `impi mcp refresh <server> --as
  <user id> --add` as a person who is listed it, then `impi reload`.
- A tool the agent has can still be **refused per call**: `not available
  through this gateway` — the conversation is on one of the agent's gateways
  that lacks the capability (a channel-admin tool asked for from Slack when the
  agent is also on Mattermost); `not available in this conversation` — the
  application entitled this conversation to fewer tools.
- The whole typed-tool server is off if `TOOL_ENABLED=false`.
- Skills need `read` + `bash` in `runtime.tools` to run on `pi` and `claude`;
  on `antigravity` `read` alone, on `codex` neither (both are refused there — Codex hands the model the
  skill, and its scripts have no shell).

## "Permission denied" inside an agent

The agent's process is confined (Landlock): it reads its profile, the skill
library, the system and the files it is handed, and writes only its
conversation's memory and files (`$AGENT_FILES_DIR`), its own `$TMPDIR` and
its own `$HOME`. The startup log and `impi doctor` say each agent's level
(`confinement: … assistant=conversation`). Narrowest fix first: have the skill
write to `$AGENT_FILES_DIR` or `$TMPDIR`; declare the path in `agent.yaml`
(`runtime.confinement_read` / `confinement_write`) and reload; set
`runtime.confinement: agent` when its conversations must share files;
`runtime.confinement: off` only for an agent trusted with everything the
engine's user can reach. In a container of its own, declared paths do not
apply — the level does.

## A skill fails to connect: `Connection refused` is not this, `Permission denied` on connect is

A confined process connects over TCP only to the ports the deployment names
(`RUNTIME_NETWORK_PORTS`, 443 and 80 by default) and the ports of the services
its environment points it at by URL — the tool server, the browser, the secret
broker, a proxy; any other port answers `EACCES` / `PermissionError` on
`connect`, and binding a port answers the same. The startup log and
`impi doctor` say so (`network: a confined process connects to tcp ports …`).
An internal service on a port of its own goes in `runtime.network_ports` of
the agent that needs it (reload applies it to the next process), or in
`RUNTIME_NETWORK_PORTS` for every agent. A kernel whose Landlock predates
network rules (before Linux 6.7) leaves the network open and says so in the
same line.

Under the gVisor mechanism the picture is the other way round: the internet
answers on every port, and of this machine a sandboxed process reaches only
the loopback ports carried in — a service on the machine it was not pointed
at by a loopback URL answers `Connection refused`, and one addressed by the
machine's own network address is not reachable from a sandbox at all. Name
its port in the agent's `runtime.network_ports` and address it by
`127.0.0.1`. A carried port that accepts the connection and closes it at once
is a service that is not listening on the machine: the way in is there, and
nothing is behind it.

## Under gVisor an agent does not answer: `confinement: …` in its process's output

With `RUNTIME_CONFINEMENT_MECHANISM=gvisor` a process that cannot be sandboxed
is not started: every confined agent the engine starts is down, and an agent
in a container of its own is not affected. Read the confinement line first —
at startup, or from `impi health`, where it is a failure (`✘`) with the
reason in it.

The same reason reaches you from the process itself. The launcher writes it
on the process's stderr, beginning `confinement:`, and ends with status 126
(a `runsc` that starts and cannot make a sandbox says so in its own words,
with its own status):
it is in the engine's log as that process's stderr, and in the error of the
turn that needed the process ("exited with code 126 … last stderr:
confinement: …"). The `run_python` worker's goes to the engine's own stderr,
and the program fails.

- `runsc (gVisor) is not installed, or not on PATH` — install it, or name it
  with `RUNTIME_GVISOR_BIN`. The `gvisor-bin/` directory of the release
  goes beside it.
- `… is gVisor release N: older than 20261130 …` — update gVisor.
- `a gVisor sandbox did not start: …` followed by runsc's own words — the
  machine refuses it: no user namespaces for this user, the engine is itself
  in a container without capabilities (the compose install — use Landlock
  there), or is itself inside gVisor.
- `passt is not installed: …`, with `RUNTIME_GVISOR_NETWORK=sandbox` — install
  `passt`, or choose `host` knowing it restricts nothing of the network.
- `no name server the sandbox could reach: …` — every resolver the machine
  lists is on its loopback; name one with `RUNTIME_GVISOR_DNS`.
- `<program> is not installed, or not on PATH` — the agent's own program
  (`pi`, an ACP adapter) is not found by the engine; nothing of gVisor's.
- `… does not say which gVisor release it is` — `RUNTIME_GVISOR_BIN` names a
  program that is not `runsc`.
- `no sandbox could be prepared: …` — the engine could not write under
  `{DATA_DIR}/sandboxes` (permissions, a full disk).

A tool that works under Landlock and fails in a sandbox is usually one of
three things: it behaves differently as root (the process is user 0 inside),
it needs a system call gVisor does not implement, or it reaches for a path
that was refused before and is simply absent now ([gvisor.md](gvisor.md)).

## "refusing to start the runtime: … holds a value it would run as a command"

The model credential (`~/.impi/pi/agent/auth.json`) holds a key that begins
with `!`, which `pi` would run as a command. No login writes one, so something
else did — an unconfined agent, a hand edit. No runtime starts until it is
gone: replace the file with a fresh `impi login`, then look for what wrote it.

## A skill sees its variable unset

A user's agent inherits a base set of the engine's environment (`PATH`,
`HOME`, locale, proxies, certificates, `PI_*`) plus what is named: `runtime.env`
in its `agent.yaml` (or `AGENTS_ENV__<AGENT>`) and `RUNTIME_ENV` for every
agent. The value itself must be in the engine's process environment — a
compose `environment:` entry or a `compose.d/` drop-in; a line in `conf/.env`
does not reach an agent. See [configuration.md](configuration.md).

## A tool call fails with `session required`

The call named no session: every process the engine starts names one, so
something else called the tool server by hand with an agent's token. Not a
configuration problem — the log names the agent whose token it was.

## `mcp: a request with Origin … refused`

Something reached the tool server's MCP route (`POST /mcp`, where a `claude`
agent's model calls the engine's tools) from a browser: a browser always
sends an `Origin`, a runtime's process never does, so the route refuses any
request carrying one (403) before reading it. A page that pointed a name of
its own at the tool server's address is what this stops; nothing to change
unless something of yours means to call the route from a browser, which it
cannot.

## `Read-only file system`

The containers run with a read-only root; something wrote outside its
volumes and memory. See [installation.md](installation.md#the-boxes-the-services-run-in)
for the drop-in that gives a path a tmpfs.

Every turn failing with `EACCES` or `EROFS` on `auth.json` is the runtime's
agent directory (`IMPI_HOME/pi/agent` on a compose install,
`PI_CODING_AGENT_DIR` wherever it points): the engine logs `the runtime's agent
directory …` at ERROR at startup. The runtime locks beside `auth.json` before
every model call and the engine creates its files there before any agent runs,
so the directory must be writable by the engine.

## A conversation keeps failing after someone sent a picture

A model backend that refuses an image refuses it **on every later turn too**: the
runtime session replays its history, so the bad picture is in every request. The
engine only shows the model files whose bytes really are a PNG/JPEG/GIF/WebP (a
corrupt or renamed file travels as a path instead), so this should not happen —
if it does, the log says so and names the way out:

```bash
impi sessions delete <agent> <conversation>
```

That forgets the conversation (inventory row + the runtime's memory for it + its scheduled tasks,
and the conversations agents with `delegation_session: per_conversation` keep
for its tasks) and the next message starts fresh — with the engine running
too: a process still holding the conversation ends before that message's
turn. See [files.md](files.md).

## A scheduled task didn't run

Ask the scheduler before guessing — an idle ticker and a dead one look the same
from outside:

```bash
impi task status          # alive / stale / never / absent, and the next wake-up
impi task runs <task>     # every occurrence, with the reason it ended that way
```

- **`absent`** — `SCHEDULER_ENABLED=false`. Off on purpose, not broken.
- **`stale` or `never`** — the loop is not ticking; `impi logs` will have the
  reason, and the heartbeat carries the last error it hit.
- **the run says `missed`** — it was later than its grace window (half the
  period, 2 min…2 h), or it was late and the task has `on_missed: skip`. A
  catch-up happens once, not once per missed interval.
- **`no_agent`** — the agent isn't running: no profile, or no token.
- **the task is `paused`** — five failures in a row pause a task; it said so in
  the conversation. `impi task resume <task>`.

Times are read in the task's own zone (`impi task show` prints it). The container
runs in UTC, so a schedule written without a zone means UTC — set
`SCHEDULER_TIMEZONE`. See [tasks.md](tasks.md).

## Changes to a profile don't take effect

- **Editing** an agent (`agent.yaml`, `SYSTEM.md`, skills) applies with a **reload**:
  `make reload`. Reload re-reads profiles and drops idle sessions; conversation
  memory survives.
- Adding a **new** agent requires a **restart** — agents are enumerated at startup.

## After a reboot, some containers are up and `ward` (or the engine) is not

Only on Docker, and only with a daemon older than 29.0. It restores
`restart: unless-stopped` containers in no particular order, and the secret
broker lives inside the store's network namespace: reached first, it is refused
at creation — `cannot join network namespace of a non running container` — and
nothing retries, because no process ever ran for the restart policy to watch.
From the outside it looks like a broker that broke: `impi ward status` says
`cannot reach the secret broker`, and every agent that needs a secret is
refused.

`impi doctor` names it — the container that exists and is not running, with
that error — and the fix is `impi start`: it applies the order the daemon does
not know and is safe to run on a stack that is already up. Then unlock the
store, as after any restart. Docker Engine 29.0 waits for the namespace's
owner, so upgrading removes the step.

An engine container that did not come back either shows up on the same line of
`impi doctor`, with whatever the daemon recorded, and `impi start` brings it
back too.

## Stopping / stray subprocesses

`make stop` signals the engine (SIGTERM) so it can close its `pi` children, then
sweeps any orphaned `pi` processes left by a previous hard kill.

## Inspecting or clearing session state

The inventory maps conversations to runtime session ids (it is inventory, not
the source of truth — the runtime's own memory is: `pi`'s files under
`{DATA_DIR}/sessions/<agent>/`, a `claude`, `codex` or `antigravity` agent's session in the
adapter's home, with the engine's note of it on the conversation's record in
the inventory; a
deployment from before v0.62.0 finds its `pi-sessions/` moved there at the
first start). The commands below read whichever
backend the deployment configured, so they answer the same whichever it is; see
[storage.md](storage.md). To list or clean up sessions:

```bash
impi sessions list                       # every conversation, and whether its memory is kept
impi sessions delete <agent> <conv>      # forget one
impi sessions purge-idle --days 30       # forget everything idle that long
```

The library ships the same three commands as `python -m crucible.sessions_cli`,
but that entry point resolves the database with `crucible`'s own default filename
— against an impi deployment it opens a file nobody writes and reports an empty
stand. Use `impi sessions`, or pass `--db` (on `sql` it does nothing: `DB_URL` names the database).

---
name: engine-diagnostics
description: Work out why something in the engine is not working — an agent that never starts, a turn that fails, a tool that is refused, widgets or commands that never arrive, a task that does not fire. Use whenever the operator reports that something is broken, missing, or silently doing nothing.
---

# Diagnosing the engine

Work from evidence, not from a guess. Most reports fall into one of a few layers,
and each has a cheap check that tells you which one you are in.

Reference: `$IMPI_ROOT/docs/troubleshooting.md`.

When the question is "can agent X reach Y" or "is this safe" rather than "why
is this broken", the answer is in `$IMPI_ROOT/docs/security.md`: the four
boundaries, what an agent with a shell can reach in the default deployment
versus a container per agent, where data and credentials live, the known
limits. Quote it rather than reasoning it out.

## 0. What you can see from where you are

You run inside the engine's own process tree, so:

- **You can** read `$IMPI_ROOT` (the engine's code and docs, the library's
  pages in `docs/crucible`), `$CRUCIBLE_ROOT` (the library's code — most of
  what the engine does), `$AGENTS_PATH` (profiles), the
  config file (`$DOTENV_PATH`, `/app/conf/.env` in a container), and run
  `impi health`, `impi task status`, `impi task runs`, `impi sessions list`,
  `impi skill list`, `impi agent list`.
- **You cannot** read the engine log: it goes to the process's stdout, which the
  container runtime captures. Ask the operator for `impi logs` (or
  `impi logs -f`); in a source checkout it is `data/logs/engine.log`.
  `impi doctor` is likewise a host command — it checks compose, the container
  runtime and its version, every container that exists but is not running
  (with the daemon's own error and the fix), file permissions, whether the
  engine reported readiness, and which inventory it actually reached. That
  last one matters when the tasks or conversations an
  operator expects are simply not there: the inventory is a SQLite file by
  default but can be a database on a server — PostgreSQL, MySQL or MongoDB
  (`$IMPI_ROOT/docs/storage.md`) — and a setting that did not arrive leaves the
  engine reading an empty one. The first start after an update to the
  relational store adopts an old SQLite file and logs `store: adopting <file>,
  made by an earlier version; a copy of it is at <copy>` — that copy is the
  file as it was, kept beside it.
- **Where each agent has a container of its own**, that agent's log is its own
  too: `impi agent logs <agent>`, not `impi logs`. The engine's log still has
  the engine's half of the story (a spawn refused, a host unreachable).

- **On the operator's host** (`impi escape`) all of that is yours: `impi logs`,
  `impi doctor`, `impi agent logs <agent>`, `impi ward status` run directly.
  Run them rather than asking, and quote what matters from the output.

So: gather everything you can yourself, then ask for **one specific thing** from
the log rather than "send me the logs".

## 1. An agent does not exist / never answers

```bash
impi agent list          # profiles the engine can see
impi health              # Mattermost reachable + the agents dir
```

The whole profile set is refused — no agent starts, `impi health` shows the
line — when a profile is laid out the old way or has no personality:
`SYSTEM.md is at …/.pi/SYSTEM.md; it lives beside agent.yaml now` (and the same
for `skill <name> is at …/.pi/skills/<name>`) means move the file where the
message says; `no SYSTEM.md beside it — the agent's personality is missing`
means write one. Since v0.62.0 a profile is `agent.yaml` + `SYSTEM.md` +
`skills/<name>/`, and `.pi/` holds only `pi`'s own files.

An agent is skipped at startup, with a log line, when:

- **no token** — `AGENTS_MM_TOKEN__<NAME>`, or the Slack pair, or the unsuffixed
  `MATTERMOST_TOKEN`/`SLACK_*` for the default agent (`AGENT_NAME`);
- none of its gateways has tokens — a gateway without them (`slack` because
  the global `GATEWAY` is, with no Slack tokens) is left out with a logged
  reason and the agent runs on the rest; it is skipped only when none is left;
- `AGENTS_ENABLED` is set and does not list it.

A **new** agent needs a restart; agents are enumerated once at startup. Profile
edits need only a reload.

An application of the operator's own on the bare `crucible` library (not impi)
that fails building an agent's gateway with `the slack gateway needs
crucible-kit[slack]: pip install 'crucible-kit[slack]' (No module named …)` — or the
same for `mattermost` — installed crucible without the platform's extra:
`slack-bolt` and `mattermostautodriver` are extras
(`crucible-kit[slack,mattermost]`). impi's own image carries both; this never
happens there.

The **engine itself refuses to start** on a setting it cannot honour, and says
which in the first lines of `impi logs`:

- `MODEL_PROXY_ENABLED needs connections (CONNECTION_*)`: the model proxy
  spends a person's connected account, so it needs a connections provider
  configured; set one up (the connections skill) or turn the proxy off. An
  engine that starts but logs `MODEL_PROXY_ENABLED, but no
  MODEL_PROXY_URL__<PROVIDER> names where an account's model is called` has
  the proxy on with nowhere to send a call: every such model is refused
  (`no_upstream`) until the operator names the endpoint;
- on MongoDB, after an update that made `sessions.runtime_session_id` unique:
  Mongo will not change an index in place, so the operator runs
  `db.sessions.dropIndex("runtime_session_id_1")` once, then starts again
  (`$IMPI_ROOT/docs/storage.md`);
- `INTEGRATIONS_UI_TIMEOUT` at 270 or above: the runtime's tool extension gives
  up on a call after 300 s, and a confirmation answered later would run a call
  the model was already told had failed. Lower it.
- on MongoDB, a `DB_COLLECTION_PREFIX` with a character outside letters,
  digits, `_` and `-`: the prefix goes on every collection name and must read
  in a shell without quoting (`$IMPI_ROOT/docs/storage.md`);
- a `RUNTIME_ENV`, `RUNTIME_ENV__<AXIS>` or `AGENTS_ENV__<AGENT>` entry that is
  not a variable name or a family with a real prefix, or that covers the
  engine's own (`AGENTS_*`, `TOOL_*`, `LLM_*`, …) — the error names the key;
- a `RUNTIME_EXTENSIONS` name that is not one (a `/`, `..`);
- `RUNTIME_CONFINEMENT` or `AGENTS_CONFINEMENT__<AGENT>` that is not
  `conversation`, `agent` or `off`;
- a `RUNTIME_CONFINEMENT_MECHANISM` that is not `landlock` or `gvisor`, or a
  `RUNTIME_GVISOR_NETWORK` that is not `sandbox` or `host`;
- an `INTEGRATIONS_SECRET` shorter than 16 characters or with characters
  outside letters, digits, `-` and `_` (it is a segment of a URL);
- on `STORE_BACKEND=sql` (`$IMPI_ROOT/docs/storage.md`):
  `the sql store backend needs a database URL with its driver (DB_URL)`;
  `DB_URL should begin postgresql+asyncpg://, not postgresql://` (or
  `mysql+asyncmy://`, `sqlite+aiosqlite://`): the driver is part of the URL;
  `the sql store backend runs on sqlite, postgresql or mysql; 'postgres' is
  none of them` — a `postgres://` URL, spelled `postgresql+asyncpg://`; `asyncpg is not
  installed` (or `asyncmy`): the image lacks the `postgres`/`mysql` extra;
  `DB_COLLECTION_PREFIX is for the mongo store backend`: on `sql` a database
  of its own, or on PostgreSQL a role whose `search_path` is its own schema;
- on its first store call rather than at start, with the same effect:
  `this database already holds inventory tables … but no schema version` (a
  server database that came from elsewhere — give the engine an empty one);
  `the inventory's tables are at revision N, newer than this version knows`
  (an update rolled back without moving the tables back — `impi store
  migrate --to <its newest>` on the newer version first, engine stopped;
  going back to v0.65 on a SQLite file needs none); `two conversations share one runtime session key` (an old
  SQLite file: delete one of each pair with the version that made it);
  `a value does not fit its column` (a key longer than 191 characters on a
  server); `… holds a NUL character, which PostgreSQL cannot store`;
  `another process has held the schema lock for 120 s; is a migration stuck?`
  (another engine or `impi store migrate` is moving the tables — wait for it,
  or find the one that hangs).

`impi store migrate` moves the inventory's tables by hand; `--to base` and
any step back drop what the later revisions made, rows and all, and ask first
(`--yes` skips the question) — never suggest it as a way to "reset" anything
without saying that. The secret broker adopts its own old file the same way
and logs it in its own log (`impi logs ward`), not the engine's.

After that same update a `ws` agent **starts every conversation afresh once**:
its session keys changed shape. That is expected, not a lost volume — the
agent-containers skill's "forgot everything" diagnosis does not apply.

After the update to v0.72.0 every ongoing **`claude` or `codex`
conversation starts a fresh runtime session once**: which ACP session a
conversation is used to be noted in
`{DATA_DIR}/sessions/<agent>/<conversation>/acp-session.json`, and is now
noted in the store, on the conversation's record (`resume_id`,
`session_mode`, `resume_noted_at`; revision `0002` on the relational store, fields of
the session document on MongoDB). The file is no longer read; the chat's
history is replayed as for a new conversation. Expected, once, not a fault.
The runtime's transcript of the old session stays in the agent's home
(`{DATA_DIR}/homes/<agent>/claude/` or `…/codex/`): no note names it any
more, so nothing the engine does — a reset, retention, `impi sessions
delete` — deletes it; it goes only by hand (the old `acp-session.json`,
while it is still there, names its id).
The same happens to such conversations whenever the inventory is lost or
switched (a pi conversation still resumes from its files). Every turn
starting afresh is something else: `agent <a>: session <id> of conversation
<id> was not noted (…); a later process starts afresh` (WARNING) — the store
refused the write; a read failure of the note when the session opens fails
the turn. Going back to v0.71 takes, with the engine stopped, `impi store
migrate --to 0001` on the relational store first (nothing on MongoDB).

**An agent on one of the other runtimes** (there are four: pi, `claude` —
Claude Code through its ACP adapter — `codex` and `antigravity`, below; the default runtime
is pi, or what `DEFAULT_RUNTIME` says) is
not started, the others are, when its profile asks for what that runtime has
not — the log names it: `agent <name>: runtime.loop_guard is not available on
this runtime`, the same for `fallback_models`, `models`,
`budget.tokens_per_turn`, `thinking 'off'`/`'minimal'`, and `runtime.provider
'…': this runtime calls anthropic alone`. Take the setting out; a restart picks
the agent up (a reload keeps the running config). `runtime claude:
claude-agent-acp is not installed, or not on PATH (CLAUDE_ACP_BIN)` means the
adapter is missing — the engine image ships it, a checkout installs it. A
`claude` agent cannot have a container of its own or an `impi escape` session
yet; both refuse and say so, and `impi agent sync` leaves it in the engine's
process with a note. A pi agent with a container moved to `claude` keeps its
`AGENTS_HOST_TOKEN__<AGENT>` in `.env`: the log says `agent <name> is not
started: it runs on claude, which cannot run in a container of its own yet`
until that line is removed.
**A `codex` agent** (OpenAI's Codex through its ACP adapter) has all of that,
with `codex` in the messages (`runtime codex: codex-acp is not installed, or
not on PATH (CODEX_ACP_BIN)`, `this runtime calls openai alone`), and two
refusals of its own at start: `runtime.system_prompt 'override' is not
available on this runtime: Codex takes SYSTEM.md after its own prompt only
(set system_prompt: append)` — the profile needs `system_prompt: append` —
and `runtime.tools '<name>' has no tool on this runtime: Codex reads and
searches files through its shell, which the engine keeps off (its built-ins
here: edit, write, web_search)` for `read`, `bash`, `grep`, `find` or `ls`
(`web_fetch`: `Codex has no tool that fetches a page; its web search
(web_search) reaches the web at OpenAI's side`; `ask_user_confirm`: `Codex's
own question tool is not one the engine maps to it, and the forms it puts are
declined`) — take those out. A profile written by
`impi agent add --runtime codex` or `create_agent` already has both right.
A pi agent naming `codemode` is not started either: the log says `agent <name>
is not started: agent <name>: codemode is not offered — a program that calls
the agent's tools is the engine's run_python …`, and `impi escape` refuses it
with the same words — replace `codemode` with `run_python` in its tool lists.
A `run_python` program that fails says why in the tool's answer (`did not
finish in N s`, `at most N tool calls`, `MemoryError`, `the arguments weigh N
KB, more than a call may carry`, `the value weighs N KB, more than the stash
keeps`, `does not type-check` only with `TOOL_RUN_PYTHON_TYPE_CHECK=true`,
`<tool>: this tool can only be called directly` for a tool that is not
`read_only` or that asks a person to confirm it); a failure after the program
read other people's text comes wrapped as untrusted, like such a result.
`run_python: Landlock is not available` or `run_python:
crucible-confined-monty is not installed` in the log means its worker runs
unconfined, within the interpreter's own boundary — the second is an install
that lost crucible's command: reinstall the engine. Under the gVisor mechanism
the worker runs in a sandbox with no network, and a sandbox that does not
start fails the program instead (`confinement: …` on the engine's own stderr,
beside its log).

## 2. Turns fail

- "refusing to start the runtime: … holds a value it would run as a command"
  (engine log), or a host refusing a spawn with "replace the file with a fresh
  login" — the model credential holds a key beginning with `!`, which `pi`
  would run. No login writes one; something unconfined did. Nothing starts
  until the operator replaces it with `impi login` — say so, and that what
  wrote it is worth finding.
- Every agent fails to call the model after working for days ("No API key",
  "OAuth refresh failed") — the engine refreshes the shared login (log:
  `refreshing the runtime's login failed: …`); a confined process cannot. A
  fresh `impi login` fixes it.
- A `claude` agent fails every turn, the log saying `agent <name> is not
  logged in on its runtime: log its account in, or hand it a key` (the person
  reads "The runtime that answers for me is not reachable") — it has
  neither a sign-in nor a key. pi's login is the deployment's; a `claude`
  agent signs in on its own, in its own home: the operator runs `impi runtime
  login <agent>` (a Claude subscription or a Console account; the login lands
  in `{DATA_DIR}/homes/<agent>/claude/` and reaches no other agent), or sets
  `LLM_API_KEY` / `AGENTS_LLM_API_KEY__<AGENT>`, which the adapter reads as
  `ANTHROPIC_API_KEY`. The start-up report and `impi health` say which it has:
  `<agent>: a Claude subscription (<tier>)`, `<agent>: an API key`, or
  `<agent> is not signed in — run: impi runtime login <agent>`. `impi runtime
  login` on a pi agent answers `runs on pi; pi signs in once for every agent`.
  `<agent>: whether it is signed in could not be read: …` means the probe
  itself (`claude auth status`) failed: check `CLAUDE_ACP_BIN`.
- A `codex` agent fails every turn with the same `is not logged in on its
  runtime` line: the report says `<agent> is not signed in — run: impi
  runtime login <agent> (or hand it a key: LLM_API_KEY, or
  AGENTS_LLM_API_KEY__<AGENT>)`. `impi runtime login <agent>` runs Codex's
  own `codex login` with `CODEX_HOME` at `{DATA_DIR}/homes/<agent>/codex/`;
  in the container it adds `--device-auth` — the operator opens the URL it
  prints and types the code (a ChatGPT account may need device-code login
  turned on in its security settings). A key reaches it as `OPENAI_API_KEY`.
  The report then says `runtime codex: codex-acp <version>; <agent>: a
  ChatGPT sign-in` or `<agent>: an API key`. Two warnings are about the key:
  `<agent> has both a ChatGPT sign-in and a key: codex uses the sign-in and
  never the key — remove one of the two` (a key "that does nothing" — on
  Codex the sign-in wins, on Claude the key does), and `<agent> holds a key
  it signed in with earlier, but none is handed to it now: the stored key is
  dropped at its next start — …` (the engine removes a key Codex stored —
  `auth.json` with `auth_mode: apikey` — before every start, so a withdrawn
  key stops working; a ChatGPT sign-in is never touched). `signed in with a
  personal ChatGPT account, …` is the warning about whose terms the agent
  answers under. `~/.codex` is never read. `<agent>: whether it is signed in
  could not be read: …` means the probe itself (`codex login status`, the
  Codex CLI beside `codex-acp`) failed: check `CODEX_ACP_BIN`.
- An agent does not follow a project's `AGENTS.md` or `CLAUDE.md`: it is told
  them only with `runtime.project_instructions: true` and only in a folder a
  client named (`cwd`), from that folder itself. The log says which it read:
  `agent <name>: project instructions of '<folder>' read: AGENTS.md (… chars)`
  (nothing when it has neither), or, once, why one was left out: `in '<folder>',
  not read: AGENTS.md: a link out of the folder, to …`, `… a link by its whole
  path`, `… not text` (a NUL in it, UTF-16), `… not a plain file`.
- An `antigravity` agent. `runtime antigravity: agy is not installed, or not on
  PATH (ANTIGRAVITY_BIN)`: the image was built without it — `WITH_ANTIGRAVITY=1`
  in `compose.env`, then `impi rebuild`. `<agent> is not signed in`: `impi runtime
  login <agent>`, or a Gemini key. `the runtime refused model '…'` or
  `thought_level '…'`: a name `agy models` does not list, or a level that model
  has not. `the runtime did not take the agent it was given`: the engine
  refused a session that would have run Google's own agent with every tool —
  the program is another version than the one the engine was checked with.
  `the model call failed: …`: Google's own error, a quota or a key it refused.
  A turn that ends `I stopped here: …` asked for a tool `runtime.tools` does
  not name.
- A `codex` agent knows a skill its profile does not name — the folder the
  turn works in (a client's `cwd`) holds a project's `.agents/skills/` or
  `.codex/skills/`, and Codex takes those with no switch to stop it; a
  message naming one as `$<skill>` puts its text in the turn. Not a fault:
  give the client roots only over folders meant for the agent. The engine's
  user's own `~/.agents/skills` never reach it (Codex runs with `HOME` at its
  own home, cleared before every start).
- A `codex` agent's turn ends early and the person reads `I stopped here:
  "Edit files" is not something this agent is allowed to do.` (log: `the
  runtime gave the turn up after a refused tool use (I stopped here: "Edit
  files" is not something …)`; outcome
  `replied`) — the model tried to write and `runtime.tools` names neither
  `edit` nor `write`; Codex gives the turn up at a refused write. Add one, or
  tell the model in `SYSTEM.md` not to write files. A subagent's refused
  write does not end the turn (Codex's subagents cannot be switched off;
  their writes go through the same allowlist), but the parent may wait on it
  for about two minutes.
- The turn ends with `I stopped here: "<title>" was declined.`, `I stopped
  here: nobody answered whether "<title>" may run.`, `… needs a person's yes,
  and there was nobody to ask.` or `… and nobody waits on this turn.` — the
  profile's `runtime.confirm` names that built-in, a card was due, and no yes
  came (a Deny; the card expired; no gate or a memoryless run; a turn nobody
  waits in). Codex gives the turn up on any such no; the note is written
  only when the runtime gives the turn up. Section 3 has the log lines.
- "The model's service is not answering right now" — the provider (or the
  gateway in front of it) answered with a 5xx or could not be reached. Not the
  agent, not the request: the engine log's `pi LLM error:` line names it.
  Usually gone in a minute; if not, the endpoint or the provider is down. An
  agent with `runtime.fallback_models` only shows this once every fallback
  failed too.
- Which model answered: every turn's `pi turn: … model=<provider/model>` line in
  the engine log. A move to a fallback is a line of its own, `fallback: <from>
  failed (<error>); switching to <to>` (INFO) — in the engine log, or for an
  agent in a container of its own in `impi agent logs <agent>` (as `runtime
  stderr: fallback: …`). "is not a model this runtime knows" or "cannot
  switch" there means the fallback has no login or definition — `impi health`
  names those.
- Every turn fails from the start with `EACCES` or `EROFS` on `auth.json` —
  look for `the runtime's agent directory …` at ERROR in the engine log, from
  startup. The engine creates the credential files there before any agent
  runs, and the runtime locks beside them on every model call, so that
  directory (`IMPI_HOME/pi/agent` on a compose install) must be writable by
  the engine.
- The engine does not start, or a reload is refused ("profile reload failed;
  keeping running config"), naming a provider without a model:
  `DEFAULT_PROVIDER is set (…) but DEFAULT_MODEL is not` (or `SUPPORT_…`), or
  `<agent.yaml>: runtime.provider is set (…) but runtime.model is not`. The
  runtime refuses a provider without a model on every turn; set the model, or
  clear the provider. One such `agent.yaml` stops the whole engine at start,
  not only that agent. The same for `runtime.tools entry '…': name each tool`
  — a `*` pattern or a `+name`/`-name` entry, which would hand out tools
  nobody named — and for `runtime.idle_timeout must be a number of seconds, 0
  for never`, `runtime.wrap_up_after (N) must come before runtime.timeout (M)`
  and `runtime.thinking: thinking level '…' is not one of off, minimal, low,
  medium, high, xhigh, max`.
- "pi process exited unexpectedly" — the error carries the exit code and the
  last stderr lines; read them. Usual causes: a custom endpoint that is down,
  a provider/model the backend does not have, a missing `models.json`.
- The model says a tool was denied — on pi that is pi's own permission system,
  not the engine's allowlist. See `docs/troubleshooting.md`. On a `claude` agent
  it IS the allowlist: the adapter asks the engine before each call Claude
  Code would ask a person about, and the
  log says `agent <name>: tool <tool>: reject_once` for one `runtime.tools`
  does not name (Claude Code's name for a built-in — `Bash`, `Read`, …).
  `agent <name>: tool <tool> names a file in the runtime's own home;
  refused` (any agent but pi's) is refused whatever the allowlist
  says: the runtime's home is not the agent's to write; so is `… changes files
  without naming one; refused`, a write whose request named no file. A
  `claude` agent allowed `bash` can still write there inside its
  confinement: the check reads the paths a tool use reports. `agent <name>: a
  permission asked on a session under this one` (INFO) is a subagent of an
  ACP runtime's (Codex's, or Claude Code's) asking — answered from the same
  allowlist.
- A picture the agent says it cannot see, the log saying `not showing <name>
  inline: not shown: W × H pixels, more than a picture may unpack to here` or
  `… its size in pixels does not read`: a picture that would decode past
  `INLINE_IMAGE_MAX_MEGAPIXELS` (40), or whose header does not say its size,
  is held back on purpose — a few kilobytes of PNG can unpack to gigabytes.
  Its `[attached]` line tells the model; raise the setting only for pictures
  you trust (`docs/files.md`).
- An agent that quotes only a bot's greeting, or says the history ends with
  `[… N more characters not shown]`: a bot's answer is read whole from its
  blocks and attachments, and the history is held to
  `HISTORY_MAX_CHARS` (24 000) in all and `HISTORY_MESSAGE_MAX_CHARS` (8000)
  per message. Give the agent `read_message` in `runtime.tools` to read a cut
  message whole, or raise the settings (`docs/configuration.md`).
  `read_message` answers `no message <id> in this conversation` for an id of
  another conversation, and on http, ws or a handed-on task, where it finds
  nothing; `reading a message of the conversation is not available in this
  deployment` when the application wired no reader; `the chat platform would
  not give message <id>: …` when the platform refused (the log says `read
  message <id> for <agent> failed`).
- A conversation that fails on **every** turn after someone sent a picture: the
  session replays its history. Reset just that conversation:
  `impi sessions delete <agent> <conversation>`.
- While a turn runs tools its counter says what it is on — `Running 2 tools… ·
  Reading PROJ-123` — or `waiting for you: <call>` while a confirmation card is
  up: a turn that seems stuck with that word is waiting on a person, not on a
  tool. The counter is deleted when the reply comes (`TOOL_TRACE_AFTER=nothing`,
  the default); with `TOOL_TRACE_AFTER=button` a turn that ran tools leaves a
  message — `Running 3 tools · 1 failed →` — above the reply in a thread, in a
  thread under the person's message in a direct message or a channel, and
  beside the reply after a click, a slash command or a scheduled run. Ask the
  operator to open it and paste the row that failed: it
  names the tool, its caption when the tool wrote one ("Reading PROJ-123"),
  its arguments and how long it ran; while a call runs, the counter shows
  the latest caption or the model's remark after the count, and once the
  last call has finished it reads `⚙️ N tools done · writing the answer…`
  (a remark the model made since after it): the model is composing the
  reply, the longest part of a turn on a slow model — not a tool that
  hangs. It
  never shows a result,
  by design (`$IMPI_ROOT/docs/crucible/tool-trace.md`), so "what did the tool return"
  still has to come from the log.
- "I am at capacity right now" — every runtime slot (`RUNTIME_MAX_CONCURRENT_SESSIONS`,
  default 4) holds a turn in flight. Idle sessions do not cause this any more:
  a full pool drops the longest-unused idle one for a new turn
  (`RUNTIME_EVICT_IDLE_ON_PRESSURE`, log line `runtime full: dropping idle session …`),
  and the evicted conversation resumes from disk on its next message — its
  memory is not lost. Only when every slot is **busy** does a turn wait
  `RUNTIME_ACQUIRE_TIMEOUT_S` (120) and then say so.
- A confirmation card left waiting no longer ends the turn: the turn's timeout
  stops while the gate waits. A turn that times out while a card is up has some
  other cause.
- A person is told to sign in and the agent does nothing else (notice code
  `not_admitted`, seen by that person alone) — the application's admission
  rule did not let the turn run; not the engine's doing, and not a failure.
  A scheduled run of such an agent ends as `not_admitted` for the same reason.
- "This conversation was given a model the agent may not run" (notice code
  `model_not_allowed`) — the application entitled the conversation to a model
  the agent's `runtime.models` does not list (or to one on the person's own
  account while the model proxy is off, `MODEL_PROXY_ENABLED`); nothing ran.
  The deployment settles it: list the model in `agent.yaml`, or turn the proxy
  on with `MODEL_PROXY_URL__<PROVIDER>` set. Not the engine's failure.
- "This turn ran past its time limit and was stopped" (notice code `timeout`)
  — the turn's active time hit `runtime.timeout`. The next turn's prompt is told
  which tool calls the stopped one finished and which was still running without
  a result, so the model does not redo a call that may have taken effect
  (`cut_short` on the conversation, said once). `runtime.wrap_up_after` makes a
  long turn round off — the model is told once to stop calling tools and say
  where things stand — before the limit cuts it.
- "The model stopped responding in the middle of this turn, so I stopped it"
  (`stalled`) — nothing came from the model for `runtime.idle_timeout` seconds
  (120 by default; the clock does not run while a tool runs or a card is up).
  Log line: `pi reported nothing for N.Ns; aborting the stalled turn`. A hang,
  not long work — raising `timeout` would not help; retry, or look at the
  provider. The fallback models do not take over from a stall unless the
  runtime's own request timeout (`httpIdleTimeoutMs`, 300 s unless set) comes
  before `idle_timeout`; `impi health` says so (below).
- "I thought about it but produced no answer — please try rephrasing" / "I
  looked things up but came back without an answer — please ask again"
  (`empty_answer`) — the model ended the turn with no text: the second sentence
  means it called tools, none of them a widget, form, file or message to a
  person, and wrote nothing after. The turn ends `empty`. A model or prompt
  matter, not an engine fault; with `TOOL_TRACE_AFTER=button` the trace button
  under the reply shows what it called, otherwise the log does.
- "That answer hit the model's length limit" / "The model hit its length limit
  before it had answered" (`truncated`) — the output limit went on reasoning
  or on a long answer. Lower `runtime.thinking` in the agent's `agent.yaml`,
  or ask for a shorter answer. Not an engine fault, and not an empty turn.
- **An agent answers but remembers nothing of an old conversation** — besides
  a skipped migration (agent containers), `SESSION_RETENTION_DAYS` may have
  forgotten it at startup: the log says `forgot N conversation(s) idle for D+
  days`, and only idle ones go. Memory lives under `{DATA_DIR}/sessions/<agent>/`
  (`pi-sessions/` before v0.62.0 — moved at the first start, the log says
  `moved conversation memory from … to …`); a `claude`, `codex` or `antigravity` agent keeps
  nothing under `sessions/<agent>/` — the note of its session is on the
  conversation's record in the store, the transcript itself in its home
  (`{DATA_DIR}/homes/<agent>/claude/` `…/codex/` or `…/antigravity/`); an agent in a container of its own,
  in that container's volume — `impi sessions list` says `memory=yes|no` for
  each, or `unknown` with why when the container does not answer.
- **A runtime limit set in `.env` changes nothing** — check its name:
  `PI_TIMEOUT`, `PI_SESSION_IDLE_TTL`, `PI_SESSION_DIR`,
  `PI_MAX_CONCURRENT_SESSIONS`, `PI_MAX_SESSIONS_PER_AGENT`,
  `PI_ACQUIRE_TIMEOUT_S` and `PI_EVICT_IDLE_ON_PRESSURE` are not read, and
  nothing says so; the settings are `RUNTIME_TIMEOUT`,
  `RUNTIME_SESSION_IDLE_TTL` and so on (`$IMPI_ROOT/docs/configuration.md`).

## 3. A tool is missing or refused

- **`tool <name> refused after running (agent <a>): <reason>`** in the engine
  log — the tool ran (after a yes, if it asked) and the system it spoke to
  turned it down; the reason is the one the model read. Not a bug in the
  engine: the words are the system's.
- **A skill says something is not configured that plainly is** — a user's
  agent's process inherits only a base set (PATH, HOME, locale, proxies,
  certificates, `PI_*`) plus what is named: `runtime.env` in its `agent.yaml`
  (or `AGENTS_ENV__<NAME>`) and `RUNTIME_ENV` / `RUNTIME_ENV__*` for every agent.
  Name the variable there. You inherit everything yourself, so do not test it
  from your own shell.
- **A skill fails with `Permission denied` (or `EACCES`, `Operation not
  permitted`) on a path that exists** — the agent's process is confined
  (Landlock). It reads its profile, the skill library, the system and the files
  it is handed; it writes only its conversation's memory and files
  (`$AGENT_FILES_DIR`) and its own `$TMPDIR` and `$HOME`. The startup log and
  `impi health` say each agent's level (`confinement: … assistant=conversation`).
  `confinement: no profile known for agent '<name>', so its process is not
  started` means the engine was asked to start an agent it holds no profile
  for — a profile removed or renamed while a conversation still names it, or
  an `agent.yaml` that no longer loads (the agent keeps running on its old
  profile until a new process is needed); `impi agent list` shows the error —
  fix it and reload.
  Fixes, narrowest first: write to `$AGENT_FILES_DIR` or `$TMPDIR` instead;
  declare the path in `agent.yaml` (`runtime.confinement_read: [...]` /
  `runtime.confinement_write: [...]`, absolute or relative to the profile) and
  reload; `runtime.confinement: agent` when the agent's conversations must
  share its files; `runtime.confinement: off` (or
  `AGENTS_CONFINEMENT__<NAME>=off`) only for an agent trusted with everything
  the engine's user can reach. You are unconfined yourself, so do not test it
  from your own shell. In a container of its own, declared paths do not apply
  — the level does.
- **An agent "forgot" a file from another conversation** — at the default
  level each conversation has its own files directory. Working as designed;
  `runtime.confinement: agent` shares them.
- **A skill fails with `Permission denied` / `EACCES` on `connect`, or on
  `bind`** — the network is confined too: a process connects only to the TCP
  ports named (`RUNTIME_NETWORK_PORTS`, 443 and 80 by default) and to the
  services its environment points it at by URL (the tool server, the browser,
  the broker, a proxy), and binds none. The startup log and `impi health` say
  so (`network: a confined process connects to tcp ports …`). An internal
  service on its own port goes in the agent's `runtime.network_ports`, or in
  `RUNTIME_NETWORK_PORTS` for every agent. `Connection refused` is not this —
  that is the service not listening.
- **Under the gVisor mechanism the same faults look different** (the
  confinement line of `impi health` says `gVisor` when it is on). A path the
  process was not given is `No such file or directory`, not `Permission
  denied` — the fix is the same (`runtime.confinement_read` /
  `confinement_write`). The process is user 0 inside its sandbox (`id -u`
  prints 0, the files it writes are the engine's user's outside) and `uname
  -r` says `…-gvisor`: a tool that refuses to run as root, or needs a system
  call gVisor lacks, fails only here. Its network is its own: the internet
  answers on every port, and a service on the machine answers only on a
  loopback port carried in — one the process is pointed at by a `127.0.0.1`
  or `localhost` URL in its environment, one of `RUNTIME_NETWORK_PORTS`, or
  one named in the agent's `runtime.network_ports`; addressed by the
  machine's own address it is unreachable. A port that is not carried answers
  `Connection refused`; a carried one that accepts and closes at once is a
  service not listening on the machine. File-heavy work (installing
  dependencies, searching a large tree) is several times slower, by design.
  `confinement: …` on an agent's stderr in the log is its launcher refusing to
  start it — the reasons are those of the `✘ confinement:` line below.
- **Someone clicked Allow on a tool's card and was told only an approver can
  answer** — the card is addressed to the person whose message started the
  turn, or to `TOOL_APPROVERS` when set (log: `approval … may not answer
  for …`). Working as designed; the card stays live for the right person. If
  colleagues should be able to approve, name them in `TOOL_APPROVERS`. On an
  agent with several gateways the card is in each of them, and the same person
  clicking from another gateway is another id to the engine unless the
  application maps them (`PersonKey`); impi does not, so answer the copy on the
  gateway the turn was asked from.
- **In a channel or a thread the card was seen by the asker alone** (an
  ephemeral post, "only visible to you") — working as designed: where other
  people read, the question goes to the person whose message the turn
  answers. The platform keeps no such post, so the click is what tells the
  person: on Slack the click replaces the card with "Allowed once" /
  "Denied", on Mattermost the click's reply says it beside the card; a card
  nobody clicked keeps its buttons after the question closed, and a click
  then says "This card is no longer live — ask the agent again". A card
  addressed to `TOOL_APPROVERS` stays in the open. **The card appeared in the
  open in a channel instead**, log `tool gate: could not ask … alone on
  mattermost; asking in the open` — the bot lacks the `create_post_ephemeral`
  permission (`mmctl permissions add system_user create_post_ephemeral`).
- **A whisper in Slack (a tool's card, a sign-in notice) appeared beside the
  message in the channel, not in its thread** — the thread had no reply yet;
  Slack shows an ephemeral message in a thread only once the thread is active,
  so the engine whispers at the top of the channel until then. Working as
  designed. Telling needs the conversation's history scope
  (`channels:history`/`groups:history`); without it the whisper goes into the
  thread as before, and `conversations_replies … failed` is in the debug log.
- **`/stop` or a stop reaction answered "Only the person whose message
  started this turn can stop it"** — in a channel or a thread the turn is its
  person's to end; log `a stop by <user> refused, the turn answers <user>`.
  Working as designed; a direct message has one person anyway, and Slack's
  Stop button exists there only.
- **Slack: the bot does not answer a mention in a channel** — the app lacks
  the `app_mention` event subscription (scope `app_mentions:read`; or
  `message.channels`, which brings every channel message to the engine);
  a mention posted by a workflow or another app is a bot's and is not
  answered by design.
- **In a thread the agent answers one person as if another had not spoken to
  it** — `CHANNEL_CONVERSATION_PER_AUTHOR=true` (off by default): in a channel or
  a thread each person who speaks to the agent has a session of their own, so
  what the model did with one person's rights is not retold to another; the
  thread's replies — everyone's — still reach each session as context, and the
  session id carries the person's id (`<agent>--<thread>-<user>-…` in the log).
  Such a conversation is the author's own, so a tool that acts with their connected
  account (the connection tools, an MCP tool with `${connection:…}`) acts
  there as in a direct message.
  Working as designed; turn it off where one shared memory per thread is wanted
  and nobody's own credentials are in play.

In order:

1. Is it in that agent's `runtime.tools`? It is an allowlist; nothing is ambient.
2. Was it dropped for a missing capability? The startup log says
   `tool … not advertised — gateway lacks …` (chat-admin without an admin
   client, widgets with `INTEGRATIONS_ENABLED=false`, `send_file` with
   attachments off, scheduling with the scheduler off, `connected_api_*` with
   no provider configured). An agent on several gateways: a conversation is
   told only of the tools ITS gateway can carry out, so a widget tool absent
   from a conversation on `http` and present on Slack is by design.
3. Is the whole typed-tool server off (`TOOL_ENABLED=false`)?
4. Skills need `read` + `bash` in the same list on `pi` and `claude`; on
   `antigravity` `read` alone, on `codex` neither (both are refused there): Codex hands the model the skill,
   and its scripts have no shell.

`send_file` (or `delegate`, `ask_agent` with files) refused:

- `outside the directories you may send from (…)` — the agent wrote the file
  somewhere it may not send from: `/tmp` above all, which no agent sends from.
  It writes to `$AGENT_FILES_DIR` instead (its conversation's directory at the
  default confinement level), its profile directory, or the folder a client
  named for the turn (`cwd`, http and ws).
- `a file of another conversation's` — a path into another conversation's
  attachment directory, or, at the `agent` and `off` confinement levels, into a
  folder under `$AGENT_FILES_DIR`: there a file goes from directly in it.
  Working as designed: one agent talks to many people (`docs/files.md`).

A tool added to a profile applies on **reload**; a `403 forbidden` right after
an edit means the change was not applied yet.

From an application's call policy (`ToolCallPolicy`, a library
application's; `impi` has none), also a 403:

- `refused: <reason>. Do not retry the same call` — it refused the call before
  it ran (telemetry `call_refused`, log `tool <name>: refused by a call policy
  before the call: <reason>`).
- `the result was withheld: <reason>. The call itself ran; do not repeat it` —
  it kept what the call returned from the model (`result_refused`, log `tool
  <name>: its result was refused by a call policy: <reason>`).
- A policy that raised logs `a call policy failed …`, one that answered
  something it may not `a call policy answered <type> …; refused` — refused
  either way. A note the policy gave (`narrowed to …`) rides beside the
  result, and with a program's answer as `call_notes`.

Other 403s say what happened in the body (and, only in a turn an
application runs as a step nobody waits in, `needs a person's confirmation,
and nobody can be asked in this turn` from the gate and `nobody can answer a
question in this turn` from an `ask_user_*` tool — no card was raised, the
model says what it needs). From the confirmation gate:

- `declined by the user, so the call did not run and nothing was done…` — the
  tool declares `requires_confirmation`, the card went out, and a person
  answered Deny; the text tells the model the call is final and to say it was
  not done. A human can answer **Allow for…**
  instead, which stops the questions for that agent and that tool **in that
  conversation** until the window closes (`TOOL_MAX_GRANT_S` caps it; a gateway
  named in `TOOL_MAX_GRANT_S_BY_GATEWAY` has a ceiling of its own, and at `0`
  its cards offer no "allow for…" and no window lets a call from there through);
  another thread or direct message is asked on its own.
- `nobody answered the confirmation in time, so the call did not run…` — the
  card went out and expired unanswered (`INTEGRATIONS_UI_TIMEOUT`, 90 s). Told
  apart from a Deny on purpose: the agent is expected to say it needs the
  person's approval and ask them to give it when they are back, or to go on
  with what needs none — not to retry, and not to treat the silence as a no.
  Normal in a scheduled turn with nobody at the screen; the ledger says
  `timeout`.
- `cannot be confirmed here: there is nobody to ask…` — the gate had nowhere
  to post the card: a conversation the store does not know, no live chat
  client for the agent, or the post failed (the ledger says `no_approver`).
  Without a gate at all the body is `cannot be confirmed here`; normally such a
  tool cannot even get there: with interactivity off it is left out of the
  agent's tool list (the engine log says `not advertised — gateway lacks
  confirmation`), so seeing that body means something other than the runtime
  made the call. Turn interactivity on, or drop the tool from that agent.
- `abandoned by the caller` — the card was answered Allow, but the turn that
  asked had already been cancelled or had hung up. Nothing ran; the ledger
  says `abandoned`. Normal after an operator interrupted a turn.
- `refused with what the person chose on the card: <reason>. Tell the user` —
  the person said yes, and the application would not run the call with what
  they chose on the card's fields (telemetry `answers_refused`); the reason
  and the fix are the application's.
- `not asked: <reason>. Tell the user, and do not retry` — an application's
  own gate decided not to put the question at all and said why (a budget of
  questions for the turn, a policy). Not seen with the engine's gate, which
  always asks; the reason is the application's and the fix is on its side.
- `cannot run: <reason>. Tell the user what is missing; do not retry the same
  call` — the tool itself, asked to describe the call before the card, found
  it impossible as asked (the fragment to replace is not in the file, the
  account is not connected, the path is no file of the person's). No card was
  drawn and nothing ran; telemetry says `cannot_run`. The fix is in what the
  model was given, not in the engine.

A confirmation card with fields beside yes or no (an application on the
library adds them; `impi` adds none) logs
`tool <name>: the card's fields could not be prepared` (the application's
fields raised, named a type a card cannot ask with, or do not start at
answers they take, or label the button opening them past 75 characters —
the call is not asked, the model hears `not asked`),
`approval <token>: answers refused` (the card's form or a program's answer a
field does not take), `tool <name>: the application refused the card's
answers: <reason>` or `… could not apply the card's answers` (both the
outcome `answers_refused`), `the window's answers are not among this call's
options; asking again`, `card <token>: failed to open its form`, `card form
for <token> at <url> could not be asked` (another replica holds the card)
and `tool gate: could not redraw <post>`. The button opening the fields sits
beside what is chosen, apart from Allow and Deny (on Slack under the card's
facts, on Mattermost under its text), labelled as the application's form
says ("Change…" by default). A person pressing it is told "There is nothing on that card for you to change any more." once the card is
over (or not theirs), and "That is not an answer the card takes." for an
answer it refuses; the button needs what forms need — on Mattermost the
interactions server reachable, on Slack a live click.

**A built-in asked about (`runtime.confirm`).** A runtime's own tool the
profile lists in `runtime.confirm` puts the same card up before each call the
runtime asks the engine about (pi: every call; `codex`: every patch; `antigravity`: every read, edit and write;
`claude`: only what Claude Code itself would ask about, below) —
headed `wants to run <tool>.` with the runtime's name (`bash`, `Bash`,
`apply_patch`), a diff for a change (every file it names listed; one whose
diff the runtime did not show is `File, no diff shown`, marked dangerous),
the line for a command — under the same
`TOOL_APPROVERS`, `INTEGRATIONS_UI_TIMEOUT` and `TOOL_MAX_GRANT_S`; the turn's
clock stands while it waits, and stopping the turn withdraws it. On pi the
model reads the texts above as `tool error: …` (`tool error: declined by the
user`, the unanswered one, `cannot be confirmed here…`, the nobody-waits one,
`forbidden`), and `tool error: <tool> cannot be confirmed here: there is no
tool server to ask` when `TOOL_ENABLED=false`; on any other runtime than pi the
runtime's request is rejected, and a turn the runtime gives up on ends with
an `I stopped here: …` note (section 2). Log lines:

- `agent <a>: tool <tool>: asked, <outcome>` (ACP) / `built-in <tool> of agent
  <a>: asked, <outcome>` (pi) — `allowed`, `denied`, `unanswered`,
  `no_approver`, `nobody_waits`.
- `agent <a>: tool <tool>: the turn was stopped while a person was asked;
  cancelled` — a stop mid-card; the card was withdrawn.
- `built-in <tool> of agent <a> needs a confirmation and there is nobody to
  ask` (warning) — interactivity is off. Such a built-in is not dropped from
  the agent's list as a confirmed typed tool is: every call the runtime asks
  about is refused.
  Turn interactivity on, or take it out of `confirm`.
- `agent <a> asked about built-in <tool>, which its profile does not ask
  about; refused` (warning) — the confirm route was called for a tool the
  profile does not list; the caller read `forbidden`.
- `agent <a>: tool <tool>: the runtime offers no way to allow it once;
  refused unasked` (warning, ACP) — the adapter's request had no "allow
  once"; a yes is never answered "always", so the call was refused and the
  turn ends with `I stopped here: "<title>" needs a person's yes, and the
  runtime offered no way to allow it just once.`
- `built-in <tool> of agent <a>: conversation <id> is on gateway <gw>, which
  carries no card; refused` (any runtime) — the turn runs on a gateway that
  puts no card up (a task another agent handed over, an MCP client); nobody
  was asked and no window was read. On pi the model read `cannot be confirmed
  here: there is nobody to ask`; on any other runtime than pi the turn ends with `I
  stopped here: "<title>" needs a person's yes, and there was nobody to ask.`
- A confirmed tool on `claude` that ran without a card: only the calls Claude
  Code itself would ask about wait — a shell command it judges read-only
  (`ls`, `cat`, `git status`), a read or search inside the agent's working
  folder and a fetch from a host it preapproves run without the engine being
  asked; an edit or write, a command that is not read-only and a read outside
  the working folder do wait. Not a fault.
- Refusals at start — `runtime.confirm 'X' is not a built-in tool of this
  runtime …`, `runtime.confirm 'X' is never asked about on this runtime: …`
  (`web_search` on `codex` and `antigravity`, `ask_user_confirm` on `claude`: the runtime runs
  it without asking the engine) — and the load errors (`runtime.confirm names
  'X', which runtime.tools does not …`) are in the **agent-builder** skill.
  The agent does not start; `impi health` says why, and a reload keeps the
  profile that ran.

**A built-in ran without a card, or the allowlist did not stop it, on
`claude`/`codex` — check `runtime.session_control`.** (Not on
`antigravity`: every mode asks there.) With it on, a client
may put the session in one of the runtime's modes that does not ask the
engine (`acceptEdits`, `auto`, `bypassPermissions` on `claude`;
`workspace-write`, `agent`, `agent-full-access` on `codex`), and then
`runtime.confirm` and the refusals of a write into the home or of one naming
no file stand before none of its built-ins' calls — only confinement does.
On `codex` the allowlist neither, for writes: its patch tool is always
there, so an agent allowed neither `edit` nor `write` writes in such a mode;
a `claude` session has only the built-ins `runtime.tools` names, in every
mode, so on `claude` a built-in outside the allowlist running is not this. Not a fault of the gate: the cost of the setting
(`$IMPI_ROOT/docs/creating-agents.md` "What turning it on costs"). Log lines:

- `agent <a>: conversation <id> is in mode '<mode>' (<how>), in which the
  runtime does not ask the engine before it acts: …` (WARNING) — every time a
  session enters such a mode; `<how>` is `chosen by a client`, `restored in a
  new process` (remembered for the conversation, put back after a reap, a
  reload or a restart) or `the runtime's own change`.
- `agent <a>: conversation <id> put in mode '<mode>' by a client` / `… put
  back in mode '<mode>'` (INFO).
- `… was in mode '<mode>', which the runtime no longer offers; it stays in
  '<current>'`, `… could not be put back in mode '<mode>' (…); it stays in
  '<current>'` (WARNING) — the remembered mode was not restored.
- `agent <a>: mode '<mode>' of conversation <id> was not noted (…); a later
  process starts without it` (WARNING) — the store refused the write.
- `agent turn for <session> hands the runtime its own command '/<name>'`
  (INFO) — a person's `/` message went to the runtime as written.
- `agent <a>: a prompt starting with '/' would be the program's own command,
  not a message to the model; refused (runtime.session_control is off)` — a
  scheduled `prompt` task starting with `/` on an agent with the setting off;
  `… refused (not handed as a person's command)` — the same with the setting
  on: a task's prompt is never a person's command.

The `<id>` in these lines is the runtime session id, `<agent>--<conversation>`:
the conversation is the part after `--`, as `impi sessions list` shows it (an
id the engine had to clean carries a digest — look it up in that list).

To put a conversation back: a client sets an asking mode (`default` on
`claude`, `read-only` on `codex`), or reset the conversation (`impi sessions
delete <agent> <conversation>`), which forgets the remembered mode. The live
process keeps the mode until it ends: a turn running meanwhile finishes in
it, and the idle process is ended by the conversation's next turn — or sooner
by `impi reload` or the idle reaper. To stop it for the agent: take
`session_control` out of `agent.yaml` and reload — each process restarts at
its next turn in the mode that asks, and a remembered mode is not put back
while the setting is off. A `pi` agent with the setting is not started:
`runtime.session_control: this runtime has no session modes or commands of
its own to hand a client …`.

And from the session check:

- `session required` — the call named no session at all. Every process the
  engine starts names one (a scheduled, memoryless run under a one-off id), so
  this is something else calling the tool server by hand with a token it found.
  Not a configuration problem; worth telling the operator which agent's token
  it was (the log line names the agent).
- `session not proven` — the call named a conversation without that process's
  own `TOOL_SESSION_PROOF` (log: `named session … without its proof; refused`).
  The engine's own runtime always has it; this is a stale process from before
  a restart, or something in the agent's container calling the tool server by
  hand. Not a configuration problem.
- `not available in this conversation` — the agent has the tool, but the
  application entitled this conversation to fewer of them (its process was
  started with a manifest listing only those), and the model called one it
  read about elsewhere. Not a configuration problem: the application decides
  per conversation; the log line names the conversation and the agent.
- `not available through this gateway` (403) — the agent has the tool through
  another of its gateways (`AGENTS_GATEWAY__<AGENT>=mattermost,slack`), but the
  conversation is in one without the capability it needs: a channel-admin tool
  asked for from Slack. Not a bug; the same call from the other gateway works.
  The same answer in a turn on a task another agent handed on (`delegate`):
  such a turn has no person and no conversation of anybody's, so widgets,
  confirmed tools, `send_file`, connected accounts and `delegate` itself are
  refused there by design.
- `over_budget` — the turn spent past `runtime.budget.tokens_per_turn` (told to round
  off at the budget, stopped a quarter past; log `pi turn spent N tokens against a budget of M`).
  `budget_spent` — a daily rule of `runtime.budget` (`tokens_per_day`, `usd_per_day`, the
  `…_per_person` pair): nothing ran, the day turns at 00:00 UTC; the log names the rule and the
  person, telemetry says `BudgetHit`. Raise the budget or wait; neither is a bug.
- Tasks handed between agents — `X is not an agent you trust; hand the task on
  with delegate` (`ask_agent` to an agent the asker's `runtime.trusted_agents`
  does not name), `no agent named 'X' runs here` for an agent that does run —
  the application's entitlement (`Entitlement.agents`) does not let this
  person's conversation ask it, and `list_agents` leaves it out for them
  (working as designed; the application's rule, not the engine's), `asker_turn_ended` in `delegation_status` (the asker answered or
  was stopped before `await_agents`; the trusted task was called off, and the conversation got a notice saying so —
  `ask_agent` waits for the answer, `ask_agent_later` leaves it for `await_agents` in the same turn; a trust with
  `outlives_turn: true` lets the task go on instead, answered as a later turn — log `task <id>: the asker's turn ended
  without reading <agent>'s answer; it comes as a turn of <asker>'s` when the turn never awaited it (by design); on
  `http`/`mcp` a notice said between
  turns is owed to the conversation and opens the next turn, log `a notice for <conversation> arrived with no turn
  running; owed to the conversation`), `answer_refused` (the application's `answer_scope` would not have the turn on
  the answer run — the person left the group, say; they were told in its words; log `task <id>: the turn on the answer
  was refused: …`), `X is still on task <id> from this conversation; await or cancel that task first` (an agent that
  keeps one conversation per asking conversation takes one task at a time), `delegation_status` with no id listing the
  tasks still running from the conversation and what each agent is doing, a message a person sent while a turn ran
  that got no answer until the next one (`JOIN_RUNNING_TURNS` is off, the default — on, it joins the running turn
  and the log says `a message joined the running turn in <agent>/<conversation>`; one the turn never read is
  queued as the next turn; an `antigravity` agent's turn takes none, a `claude` or `codex` agent's turn takes one only where its adapter takes steering, which the
  start-up report says), `conversation_forgotten` (the application
  started the asking conversation over while the task ran — `impi` itself never does; log
  `conversation <id> of <asker> forgotten: <agents> forgot their tasks from it`), a trusted agent's turn that ended
  `empty_answer`, `truncated`, `timeout` or failed posts **no notice** to the person — the code is the `notice`
  `await_agents` returns and the asker words it; a notice that does appear as "jira: …" is one said to the person
  (the turn was not admitted, a tool's note about the turn); its card is copied to every gateway the asker's
  conversation is live in, `X cannot take a task here` (the other agent
  runs nowhere the engine can open a turn: no profile, or a ws-only one), `no
  task '<id>' was handed on from this conversation` (the id is another
  conversation's or another agent's), `<file> changed after the card was
  shown; ask again` (the file was rewritten between the card and the yes),
  `<path>: not a file the person sent in this conversation` (a path under the attachments directory that this
  conversation did not receive — another conversation's file; the model names a received file's own path),
  `<file> is not the file the person sent any more; it does not go` (the file at the path is no longer what
  arrived: changed in place), `this conversation could not be resolved — nothing was handed on` (the card was
  drawn outside a known session),
  `undelivered` in `delegation_status` (the asker's conversation stayed busy
  for ten minutes; the answer is in the record, the model asks for it), and in
  the log `task <id>: … stayed busy; the answer is in the record alone` — see
  `$IMPI_ROOT/docs/creating-agents.md` "Handing a task on".

### What `impi health` may add

- `! agents X, Y run unconfined in the engine's own process space with a shell …`
  — not a bug: those agents run at confinement level `off` (or the kernel has
  no Landlock) and can read the environment of every process in the engine's
  container. The answer is confinement (drop `off`), a container per agent, or
  no shell for them (`$IMPI_ROOT/docs/security.md`).
- `network: a confined process connects to tcp ports 443, 80 and the services
  its environment points it at; binds none` — what a confined process reaches. `network: not
  restricted — …` names why: no Landlock, a Landlock before network rules (ABI
  4, Linux 6.7), or `RUNTIME_NETWORK_PORTS` left empty.
- `shared dirs under <root>: crm-code (assistant, coder)` — the directories
  agents share (`runtime.shared_dirs`) and who shares each; every agent named
  reads all of that directory.
- `confinement: Landlock ABI N; a=conversation, b=agent; unconfined: support`
  — each agent's level. `! confinement: this kernel has no Landlock` — every
  agent runs unconfined; the host's kernel (Linux 5.13+ with Landlock in its
  LSM list) decides, not the engine.
- `confinement: gVisor release N, network: sandbox; a=conversation; unconfined:
  support` — the deployment chose the other mechanism
  (`RUNTIME_CONFINEMENT_MECHANISM=gvisor`): each confined process runs in a
  gVisor sandbox of its own, started with `runsc`. The levels mean the same.
  `in a container of its own, held by Landlock there: x` names agents the
  sandbox does not apply to. With it comes `network: a sandboxed process has a
  network of its own — …` (the internet on every port; of the machine only the
  loopback ports named) or `! network: not restricted —
  RUNTIME_GVISOR_NETWORK=host …`.
- `✘ confinement: gVisor cannot hold a process here — <reason>; no confined
  agent's process the engine starts will start` — a failure, not a warning:
  gVisor is never fallen back from, so every confined agent the engine
  starts is down until it is fixed (one in a container of its own still
  runs, and the line names it). A process that was refused says the same on
  its stderr — `confinement: <reason>`, exit code 126, or `runsc`'s own
  words and status where it started and could not make a sandbox — which is
  in the engine's log and in the failed turn's error. The reason is the launcher's: `runsc (gVisor) is not installed, or not on PATH`
  (install it or set `RUNTIME_GVISOR_BIN`), `… older than 20261130`
  (update gVisor), `passt is not installed` (install it, or
  `RUNTIME_GVISOR_NETWORK=host`), `no name server the sandbox could reach`
  (set `RUNTIME_GVISOR_DNS`), `… does not say which gVisor release it is`
  (`RUNTIME_GVISOR_BIN` names something that is not `runsc`), `no sandbox
  could be prepared: …` (the engine cannot write under
  `{DATA_DIR}/sandboxes`), `<program> is not installed, or not on PATH` (the
  agent's own program is missing — not gVisor's fault), or `a gVisor sandbox
  did not start: …` — the
  machine refuses it: the engine is in a container without capabilities (the
  compose install — the mechanism there is `landlock`), has no user
  namespaces, or is itself inside gVisor. Setting the mechanism back to
  `landlock` and restarting is the way to get the agents up at once; say that
  it changes what holds them, and let the user decide.
- `! the engine itself runs inside a gVisor sandbox: …` — the engine's pod or
  container is run by gVisor (a Kubernetes `RuntimeClass`). The node is
  protected from the pod; inside it there is no Landlock, so no agent's
  process is confined and conversations are not kept apart, whatever the
  levels say. Not something a setting here fixes
  (`$IMPI_ROOT/docs/gvisor.md`, "Kubernetes").
- `receiver secret missing (INTEGRATIONS_SECRET)` — the engine mints one on its
  next start; slash commands are then re-registered under the URL health prints.
- `connections: gitlab (agents: all) — register https://…/oauth/callback …`
  — people may connect accounts; `!` lines after it say what keeps a connect
  or a tool from working (no TLS, interactivity or the tool server off, an
  agent named that does not run, a provider allowed to agents on ws/http, where
  nobody may connect). The
  **connections** skill has the rest.
- `extensions in …: a, b; enabled (RUNTIME_EXTENSIONS): none` — an extension
  in `_extensions/` loads only when named in `RUNTIME_EXTENSIONS`.
- `fallback models: a: p/m → q/n; …` — the models each running agent moves on
  to when its own fails the way a service fails, as configured.
- `! a stalled turn is ended by idle_timeout before the runtime's own request
  timeout (httpIdleTimeoutMs) fails the request … <agent> (idle_timeout Ns,
  request Ns)` — a model that takes the request and never answers is stopped by
  the engine as stalled, never failed by the runtime, so the fallback models
  never run. Set `httpIdleTimeoutMs` below the agent's `idle_timeout` in its
  `.pi/settings.json` (beside `agent.yaml`) or the runtime's `settings.json`, or
  raise `idle_timeout`.
- `! fallback models with no login or definition for their provider where the
  agent runs: a → q/n …` — the runtime will not switch to that model. A login
  in `auth.json` (`impi login`) or, for an agent the engine runs, a definition
  in `models.json` fixes it; an agent in its own container is handed
  `auth.json` alone. A key the runtime takes from the environment is not seen
  here, so with `LLM_*` this may be a false alarm.

## 3b. A table or a chart in Slack looks wrong

A Slack reply is posted as blocks: prose as sections, a Markdown table as a
`table` block, a ```` ```chart ```` block (markvis 2) as Slack's chart when it is
`bar`, `line`, `area` or `pie` and within what Slack draws: at most 12 series
(a pie: 12 segments, its first series only), 20 x values, labels cut to 20
characters and the title to 50. Two charts go in one message; a third starts
another message, still drawn. A chart shown as a table instead is one of
three things: a block that broke the format — the line above the table says
which (`_chart not drawn: E_…_`, the markvis error word: `E_UNKNOWN_TYPE`,
`E_BAD_NUMBER`, `E_EXTRA_COLUMN`, `E_BAD_DATA`…); a type Slack does not draw
(`scatter`, `radar`…); or a drawable chart past the limits above (21 x values,
13 series, two x values that cut to the same label, an empty label) — the last
two show the title and the table with no reason line, so compare the block
against the limits. The numbers are never lost. A table of more than 20
columns, more than 100 rows counting the header (99 data rows), or more than
10 000 characters of cells is flattened into a list, as every table was
before.

A reply posted as text has one of two causes, each a bug to report, and
nothing is lost either way. A post Slack refuses as blocks (`invalid_blocks`)
is posted again as text — the table flattened — and the log says `slack:
refused the reply's blocks (invalid_blocks); posting that part as text`: the
block Slack refused is the bug. A reply the engine could not build blocks for
goes whole as text, and the log says `slack: the reply's blocks could not be
built; posting as text` with a traceback: the traceback is the bug. No
setting posts every reply as text; a `SLACK_REPLY_FORMAT` left in `.env` is
not read.

## 4. Widgets, forms or commands never arrive

These come back over HTTP, so the Mattermost server must be able to reach the
receiver: `INTEGRATIONS_PUBLIC_URL` reachable from the server, its subnet in
Mattermost's `AllowedUntrustedInternalConnections`, `INTEGRATIONS_ENABLED=true`.
Slack needs none of this — it uses its socket.

A click or command that **arrives and is answered 403** with the log line
`not on the receiver's secret path` is the other case: the receiver answers
only under `<INTEGRATIONS_PUBLIC_URL>/<INTEGRATIONS_SECRET>/…`, and the URL
the platform holds predates the secret. Slash commands must be re-registered
with the URL `impi health` prints; cards posted before the secret existed stay
dead. The broker's receiver has the same rule under `WARD_CALLBACK_SECRET`.

On the `http` gateway there is no chat to deliver to: a confirmation card is a
`confirmation` event in the caller's journal (the runtime's own yes/no questions
are `actions` events) and the caller's program answers it through the API; fire-and-forget widgets, forms, slash commands and the
tool-trace widget do not exist there by design (`$IMPI_ROOT/docs/crucible/http-gateway.md`).
"Nothing arrives" on http means the program is not polling the turn's events.
Its `/readyz` answers 503 only while the engine starts; how loaded it is —
runtime slots, turns in flight — is on `/stats`.

On the `ws` gateway a service speaking protocol 1 (its first frame is not
`hello`) gets a card as a plain-text `notice` nobody can answer; with
protocol 2 (`hello {protocol: 2, features: [turns, …]}`) each conversation is
a journal of `event` frames, cards are live and answered with an `action`
frame (`outcome`: `resolved`, `redrawn`, `not_mine`, `not_allowed`), and a
reconnecting service sends `subscribe {conversation_id, after}` (a `gap`
frame first when events are past the 600 s / 500 events kept, or after an
engine restart, when `seq` starts at 1 again). The log says `ws service
<name>: protocol 2, features <list>` at each hello. What an `error` frame's
`code` means: `protocol` — a hello with another protocol or bad `features`,
or `subscribe`/`action` without `turns` granted (a reconnect without `hello`
is protocol 1 again); `not_found` — the card was answered, retired, or its
turn is over; `not_available` — a form, or interactivity is off on the engine;
`validation` —
a bad field; `not_admitted` (or the application's own code) — the admission
refused the click, the card stays live; on a `set_mode` frame
`session_control_off` (the profile does not say `runtime.session_control:
true`), `no_session` (no live session of the conversation on this engine: run
a turn first — also when it is live on another replica), `unknown_mode` (the
runtime does not offer it; the `session_modes` event lists what it does),
`mode_not_set` (the runtime refused) — an http caller's `POST …/mode` gets
`409`/`409`/`422`/`502` with the same codes; `cwd_not_allowed` — the message named
a working folder (`cwd`) and the service has no `WS_SERVICE_ROOTS__<NAME>`;
`cwd_refused` — the folder is not absolute, missing, not a directory, or
outside the roots after links are resolved (the message is not delivered).
An http caller gets `403 cwd_not_allowed` / `422 cwd_refused` the same way
(`HTTP_CALLER_ROOTS__<NAME>`). No `delta` frames: deltas are granted only
beside `turns` and only as `WS_SERVICE_DELTAS__<NAME>` (`text`, `thoughts`;
none by default; another word stops the engine at start once the hub is
built, i.e. some agent runs on `ws`) allows — the hello's
answer lists what was granted; thoughts come only from a model that shows
them (Codex on a ChatGPT account may send none) and go nowhere but that
frame. No `tool_output` frames: the feature is granted only beside `turns`
and only with `WS_SERVICE_TOOL_OUTPUT__<NAME>=true` (a non-boolean value
stops the engine at start), carries only the runtime's built-in tools (never
the engine's typed tools, whose results stay in the engine), each text cut at
100 000 characters (`cut: true`), never journaled or replayed; a slow service
loses it first (`ws service <name> reads too slowly: deltas and tool output
are dropped while its outbox is full (1000 frames)`). `tool.started` carries
`kind`, `title` and `locations` for a built-in; a `plan` event comes only
from a runtime that keeps a plan (none does today). A ws turn
writes no tool-trace record by design. A fire-and-forget
widget (`ask_user_buttons`/`ask_user_select`) on ws answers `not_found` when
clicked — keep those off ws agents. `$IMPI_ROOT/docs/crucible/ws-gateway.md` has the
frames.

For a slash command specifically, the **chat-commands** skill has the log-line
table (token mismatch, unresolvable default, no live presence, nothing at all).

**A runtime's `/command` typed in a chat did nothing** (a `claude`/`codex`/`antigravity`
agent with `runtime.session_control` on): Slack and Mattermost take a message
starting with `/` as their own slash command, answer one they do not know
themselves and never deliver it — `/status` may even be the platform's own.
Nothing is in the engine log because nothing arrived. A runtime command
reaches the agent from a chat only where the platform delivers the text; from
ws and http it always does. A `/` the engine does see reaches the model as
text when it is in a batch of several messages, carries a file, is an engine
or reaction command, comes from another agent, or is the conversation's first
message (or the first after the runtime lost its memory) — and always with
the setting off.

## 5. A scheduled task did not run

`impi task status` and `impi task runs <task>` answer this precisely — the
**scheduled-tasks** skill has the verdicts and the per-status table.

## 6. Several engine processes (replicas)

Two or more engines on one store — pods behind a balancer. What the log says:

- `lease gateway:<kind>:<agent> taken by <host>:<pid>` — this process holds
  that platform connection (Mattermost websocket, Slack Socket Mode); the others
  wait and take over when it lapses (30 s). One holder at a time is by design.
- `replica <id> at <url>: conversations are owned and forwarded` — `REPLICA_URL`
  and `REPLICA_TOKEN` are set. Without both, nothing is owned or forwarded:
  each process serves what reaches it, with its own memory of the conversation,
  and a card can be answered only where it was posted. One without the other
  logs `REPLICA_URL and REPLICA_TOKEN must both be set` at startup.
- `conversation … owned by replica <id>; N message(s) forwarded to <url>` and,
  on the other side, `replica: N forwarded message(s) for <agent> taken` — a
  turn ran on the process whose runtime remembers the conversation.
- `owner <id> at <url> did not take the turn; serving it here` — the owner's
  hub did not answer though its heartbeat lives: a network problem between the
  pods, or `REPLICA_URL` naming an address the others cannot reach (a
  `localhost`, a service name that balances instead of pointing at the pod).
  The turn still ran, here, and the conversation moved.
- `replica <id>: another process holds our lease` — two processes drew the same
  id, or one was started twice with one store; restart one.
- `task <id>: the ownership rule failed; leaving it for another replica` — the
  application's `owns` rule raised (the registry down, say); the task stays
  due and another tick asks again.
- `task <id>: run <id> was lost with its engine` — a scheduled run's replica
  let its lease lapse (the pod died); another replica closed the run as
  `interrupted` and told the person. A restart of one pod beside a live one
  closes nothing of the live one's. `task <id>: nobody owned it for <time>;
  running here` — a due task no replica took for three ticks (the conversation's
  owner is gone or the ownership rule says no everywhere) ran where it was seen.

A click on a tool's confirmation card answered "That click did not get through just now — press the button
again" (log `click for replica <id> at <url> could not be forwarded`): the pod that holds
the question is alive but did not answer the forwarded click in time. The card
stays live, and pressing again usually lands; if it keeps failing, the pods
cannot reach each other at `REPLICA_URL`.

Symptoms: a card's buttons "no longer active" right after a click, on a
deployment with several pods — the click reached a pod that does not hold the
question and could not forward it (`REPLICA_*` unset, or the owner gone). An
agent that "forgot" the middle of a conversation — its owner changed (a pod
died, or the message came through `http`/`ws`, which are served where they
arrive) and the new owner caught up from the application's history; what the
platform cannot hand back (tool calls) is not in that history.

## 7. An MCP server's tools

The startup log says `mcp: <server>(<n> tools, <trust>[, unreachable][, withdrawn])`
for every declared server. `withdrawn` means the server's tools differ from the
reviewed snapshot and none are advertised until `impi mcp refresh` and `impi
reload` (a `list_as: person` server is withdrawn only when its snapshot is
gone — see the `mcp` skill); a server with no snapshot advertises nothing; `unreachable` keeps the
tools and answers each call with the error. The check runs again every
`MCP_RECHECK_S` seconds (300) and when a server says its tools changed, so the
same `ERROR` can appear mid-life. A `list_as: person` server is different:
each person's conversation has the tools the server lists that person (asked
with their token before the turn), so "a colleague has the tool and I do not"
is expected there, and a tool nobody pinned is named in the log and shown to
nobody until the operator pins it.
The **mcp** skill has the whole list.

## 8. A file the person sent is gone

Files live under `{DATA_DIR}/attachments/<agent>/<conversation>/`, with the
record of what arrived under `attachments/.received/`. A conversation's files
go together, in one motion, when: nobody has touched the conversation for
`ATTACHMENT_RETENTION_DAYS` (14; counted from the conversation's last activity,
not the file's age — hourly sweep); the conversation was forgotten by
`SESSION_RETENTION_DAYS` or `impi sessions delete`/`purge-idle`; or the
conversation held more than `ATTACHMENT_CONVERSATION_MAX_MB` (200) and the
oldest files made room for a new one — the agent's own files in that directory
count and go the same way. The log says which: `attachments: forgot N file(s)
of M conversation(s) idle for D+ days …` (the sweep), `forgot N
conversation(s) idle for D+ days` (`SESSION_RETENTION_DAYS` at startup) or
`attachments: <conversation> over its <bytes>-byte cap; N oldest file(s)
evicted`. A tool answering `… is no longer here` is this, not a bug: the person
attaches the file again.

## 9. Telemetry: counting what happened

The engine writes one JSON line per event on the logger `impi.telemetry`
(`TELEMETRY_LOG`, on by default; `$IMPI_ROOT/docs/crucible/telemetry.md`): `turn_ended` (agent,
gateway, user, outcome — `off_schema` when an engine-started turn's answer
missed the shape it asked for — notice, duration, the model that answered,
the tools called, `usage` with tokens and pi's cost estimate), `model_called`
(one per answer of the model within a turn, with that answer's `usage` and
`credential`: `platform`, the deployment's key, or `connection:<provider>`,
the person's own account — whose spend it is), `tool_called`
(with the outcome word — `ok`, `error`, `denied`, `not_allowed`, …),
`card_answered`, `answer_judged` (only from an application that judges
answers before they are posted; impi emits none), `mcp_called`, `mcp_checked`, `task_ran`,
`connection_changed`, `mcp_grant_changed` (only from an application running the
library's MCP gateway; impi emits none), and `engine_state` every `TELEMETRY_STATE_S` seconds.
The events of one turn share a `turn_id` (`grep '"turn_id": "<id>"'` lists a
turn's model calls, tool calls and its end); a task's turn names the asker's
as `parent_turn_id`. With `TELEMETRY_OTLP_ENDPOINT` the same events go to a
tracing collector (Phoenix) as spans; with `TELEMETRY_CONTENT=text` they also
carry what was asked, answered and the tool arguments — otherwise never text.
An engine that refuses to start with `TELEMETRY_OTLP_ENDPOINT needs the 'otel'
extra` was installed without it (a bare `pip install impi`): `impi[otel]`. They are INFO lines: with
`LOG_LEVEL=WARNING` there are none. You cannot read the log yourself (§0): to
count turns, errors or tokens, ask the operator for
`impi logs | grep '"event": "turn_ended"'` (a source checkout: the same grep
over `data/logs/engine.log`), and answer "how many", "how often" or "how much
did it cost" only from lines you were given, never from a guess. An
application with its own metrics receives the same events through the
`Telemetry` port instead of the log.

## 10. Reporting back

- Name the layer and the evidence: "the agent isn't running — no
  `AGENTS_MM_TOKEN__X` in the config", not "it seems the token may be missing".
- Give the exact fix: which key, which file, restart or reload.
- If you could not confirm something, say what you would need (one log line, one
  command's output) instead of guessing.
- You may edit profiles under `$AGENTS_PATH`; the engine itself is read-only.
  Config changes are the operator's to make unless one of your tools does it.

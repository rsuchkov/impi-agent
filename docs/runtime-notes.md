# Runtime notes

The engine drives a runtime per agent (`runtime.kind` in `agent.yaml`,
[creating-agents.md](creating-agents.md#which-runtime)): the
[`pi`](https://github.com/earendil-works/pi) coding agent, the default, and
Claude Code and OpenAI's Codex through their ACP adapters. This file records
what the engine passes to each and the behaviours it relies on. The `pi`
sections are verified against `pi` 1.1.0 (the version `deploy/pi/package.json`
pins); the [Claude Code section](#claude-code-acp) against
`@agentclientprotocol/claude-agent-acp` 0.115.0, the [Codex section](#codex-acp)
against `@agentclientprotocol/codex-acp` 2.16.1 with the Codex CLI 0.178.0
(`deploy/acp/package.json`).

## The argv the engine builds

For each turn the driver spawns `pi` roughly like this (see
`crucible/runtimes/pi/runtime.py`):

```
pi --mode rpc --approve
   --session-id <agent>--<conversation>     # or --no-session for a stateless run
   --session-dir <DATA_DIR>/sessions/<agent>/<session-id>  # absent for a stateless run
   -e <engine tool-bridge> [-e <extension> ...] [-e <fallback extension>]
   --system-prompt <profile>/SYSTEM.md      # the personality, in place of pi's own prompt
   --no-context-files                       # no AGENTS.md/CLAUDE.md from the cwd or above it
   --tools <csv>                            # the single allowlist
   --no-mcp                                 # no MCP server joins in through the runtime (the engine is the client: docs/mcp.md)
   --no-skills [--skill <path> ...]
   [--provider <p>] [--model <m>]
   [--append-system-prompt <text>]
```

| Flag | Why |
|---|---|
| `--mode rpc` | line-delimited JSON over stdin/stdout — the engine's transport. |
| `--approve` | RPC mode otherwise ignores the project's `.pi/` resources; approving loads them (`settings.json`, the permission policy) from the agent's profile dir non-interactively. |
| `--system-prompt <path>` | the agent's `SYSTEM.md`, beside its `agent.yaml`, as the WHOLE system prompt — `pi`'s own coding prompt is not used. By path, so a spawn frame stays small. |
| `--no-context-files` | `pi` otherwise reads an `AGENTS.md`/`CLAUDE.md` from the working directory and every directory above it into the prompt; the agents directory is such a place, and what an agent is told is its profile's alone. |
| `--session-id` | resumes the agent's on-disk memory for this conversation; `--no-session` for a memoryless run. |
| `--session-dir` | the conversation's own session directory under `DATA_DIR` — one per conversation, so a confined process writes its memory and no other. |
| `-e <path>` | loads a TypeScript extension. The engine always loads its tool-bridge first, then the `AGENTS_PATH/_extensions/<name>/index.ts` named in `RUNTIME_EXTENSIONS` — none by default — and, for an agent with fallback models, the runtime's fallback extension (`runtimes/pi/extension/fallback.ts`), and for one with `runtime.loop_guard`, the loop guard (`extension/loopguard.ts`), and for a conversation on a person's own model account, the model proxy's side (`extension/modelproxy.ts`, which registers the model's provider as `<provider>-via-engine`, routed through the engine; the process is started on that name, so one the extension did not reach fails to start rather than call the provider itself). An agent's own container loads all four of the runtime's extensions every time; the fallback, the guard and the proxy do nothing without their variables. |
| `--tools <csv>` | the ONE allowlist over built-in, extension, and typed tools. Empty = no tools at all. A tool the application defers for a conversation (`Entitlement(deferred=…)`) stays in the list — a name left out is not registered, and nothing could load it — is named to the bridge in `TOOL_DEFERRED`, which registers it with `exposure: "deferred"` and takes it off the declared set at `session_start`; `tool_search` is added to the list so the model can load it. An MCP server declared by its pattern (`mcp__<server>__*`) stays a pattern in the list while its deferred tools are named one by one in `TOOL_DEFERRED`. pi answers a call to a tool that is not declared `Tool X not found` before any extension hook runs, so the bridge, on `message_end` of such a result for a deferred tool, declares the tool and replaces the text with "not loaded yet … loaded now: make the same call again" — once per name in a run (two calls in one message both are); a later miss is left as pi said it. |
| `--no-mcp` | still on every process: an MCP server's tools reach an agent through the engine (`docs/mcp.md`), never through the runtime. `pi` has MCP built in (since 0.99) and reads servers from its own `mcp.json` and from a trusted project's `.pi/mcp.json` — `--approve` makes the profile trusted — and `--tools` does not remove an MCP server's tools. Without this a file in the profile would start a command at spawn and add tools past the allowlist. |
| `--no-skills` + `--skill` | disables ambient skill discovery, then loads exactly the agent's declared skills. |
| `--provider` / `--model` | select the backend and model (omitted when unset). |
| `--append-system-prompt` | appends text to the true system prompt — the engine uses it for gateway-specific formatting rules (e.g. Slack mrkdwn). |

`pi`'s working directory is the agent's profile dir, so it natively loads that
agent's `.pi/*` — its settings and permission policy; the personality and the
skills are handed over by path.

A confined process is started through the launcher instead —
`python -I -S <crucible>/confinement/launcher.py --readable … --writable …
-- pi …` — which applies the Landlock rules and then becomes `pi` (under the
gVisor mechanism the launcher is `gvisor_launcher.py`, which starts `pi` in a
sandbox and stays as its parent; [gvisor.md](gvisor.md)). What the
runtime adds to the application's scope: the system paths, where `pi` and
node are installed, the profile, skills and extensions, files the environment
points at, its memory for this conversation; its agent directory
(`PI_CODING_AGENT_DIR`, set explicitly because `HOME` is the process's own)
with `auth.json` and `models-store.json` readable, room for the lock directory
`pi` takes beside them, and nothing writable there. `pi` creates either file
when it is missing, which a confined process cannot do, so the application
creates both, empty, at startup (`crucible.runtime_storage`). `pi` re-reads `auth.json`
before every model request and runs a key that begins with `!`, so a process
that could write it could have a command run in every other one; the
application refreshes an OAuth login instead (`runtimes/pi/auth_refresh.py`:
every 15 minutes, any login that expires within the hour, with `pi`'s own
code). A confined process then never finds a login it would have to refresh.

`impi escape <agent>` starts the same profile for a person in a terminal: the
flags from `--tools` down are built by the same code (`interactive_args`
beside `command_args` in `hosts/local.py`), without `--mode rpc`, the session
id and the tool bridge; `--approve` stays. The one difference in content: the
allowlist loses the tools only the engine could serve (its typed tools and the
bridge's `ask_user_confirm`), since nothing is there to answer them.

## Bumping `pi`

The version lives in one place, `deploy/pi/package.json`; `deploy/pi/package-lock.json`
pins every dependency with its integrity hash, and both images install from
the pair with `npm ci --ignore-scripts` (a mismatch between the two fails the
build). To bump: edit the version in `package.json`, run `make pi-lock`, rebuild
(`impi update` does), then re-verify the facts on this page against the new
version. `impi escape` reads the same file to compare the host's `pi`.

## Provider / model resolution

For each agent, provider and model are resolved in order:

1. the agent's `agent.yaml` `runtime.provider` / `runtime.model`, else
2. the engine default `DEFAULT_PROVIDER` / `DEFAULT_MODEL` (for the `support`
   agent, `SUPPORT_PROVIDER` / `SUPPORT_MODEL` first), else
3. nothing — the flag is omitted and `pi` uses its own configured default.

Each is resolved on its own, but a provider without a model is refused before
any process starts — at settings load for `DEFAULT_*`/`SUPPORT_*`, at profile
load for an `agent.yaml` — because `pi` 1.0 and later fail every turn given
`--provider` without `--model`. A model alone is fine: `pi` finds its provider.

## Environment forwarded into `pi`

The subprocess env is built, not inherited: a base set taken from the engine's
environment (`PATH`, `HOME`, the user, locale and time zone, proxies, certificate
bundles, `PI_*`), then the names the deployment (`RUNTIME_ENV`,
`RUNTIME_ENV__<AXIS>`) and the profile (`runtime.env`) grant, then the engine's
shared extra env, then the agent's per-agent env, then a per-session value.
Everything else the engine holds stays in the engine. An engine-owned agent
(`support`) inherits the whole environment instead. Every process also gets
`PI_OFFLINE=1`, which stops `pi`'s startup version check, its refresh of the
model catalog from pi.dev (so a model newer than the pinned `pi` arrives with
the next `pi`), its download of `rg` and `fd` for its `grep`/`find` tools (the
images ship both), and its install of a package `settings.json` names that is
not installed yet.

- `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` (and `NODE_TLS_REJECT_UNAUTHORIZED`
  when `LLM_VERIFY_SSL=false`) — only when a custom endpoint is configured; consumed
  by `pi`'s provider extension.
- `TOOL_URL` / `TOOL_TOKEN` / `TOOL_MANIFEST` — how the tool-bridge extension reaches
  the tool-server as this agent (the token identifies the caller; the manifest lists
  its allowed tools). Plus, per session, `RUNTIME_SESSION_ID` and
  `TOOL_SESSION_PROOF` — the secret that makes the server believe the id, since
  the token alone is the agent's and the same in every conversation's process.
- `TOOL_CONFIRM` — the built-ins a person is asked about before each call
  (`runtime.confirm`, those the conversation's profile still allows),
  comma-separated; only when there are any.
- `RUNTIME_FALLBACK_MODELS` — the agent's fallback models, `provider/model`
  comma-separated, without its own model and repeats; only for an agent that
  names some.
- `RUNTIME_FALLBACK_ON` — the failure texts that move a turn on as well
  (`runtime.fallback_on`), a JSON list of regular expressions; only beside a
  chain, and only when the profile names any (the default does).
- For engine-owned agents (`support`): `AGENTS_PATH` (their editable workspace),
  `IMPI_ROOT` (the engine checkout, read-only, so `support` can diagnose the engine)
  and `CRUCIBLE_ROOT` (the directory the library is installed in, read-only: its
  source; its pages are in `$IMPI_ROOT/docs/crucible`). The last is not set under `impi escape` —
  the library is inside the engine's image, not on the host.

### Fallback models

`pi` retries a failed request by itself — three times, after 2, 4 and 8
seconds (`retry` in its settings) — when the failure is one it judges
transient: overloaded, 429, 5xx, a connection error, a timeout, a stream cut
short. A spent quota, a billing error and a refused key are not retried. The
retry continues the turn with the session's *current* model, and an extension
may change that model between the failure and the retry.

The fallback extension does exactly that. On a run that failed in a way `pi`
will retry (`isRetryableAssistantError`, the same classifier) — or whose error
text matches one of `RUNTIME_FALLBACK_ON`, a failure the runtime would not
retry but that is, to the person, a service down (a gateway's `There are no
healthy deployments`) — it calls
`pi.setModel` with the next model of `RUNTIME_FALLBACK_MODELS`, and `pi`'s own
retry goes there. Nothing is prompted again, so the conversation's memory
holds the person's message once; the failed attempt stays in it as an answer
with an error. The next prompt starts on the model the turn started on, and a
new process starts on the profile's `--provider`/`--model` whatever the
session last used. The thinking level is `pi`'s to choose on the switch: the
model's own setting, else the configured default (`runtime.thinking` when the
profile sets one).

The engine logs the switch at INFO (`pi stderr: fallback: <from> failed
(<error>); switching to <to>`), and every turn's line names the model that
answered (`pi turn: … model=<provider/model>`). A model the runtime does not
know, or has no login for, is not switched to; the line says so. For an agent
in a container of its own the switch line is in that agent's log (`impi agent
logs <agent>`, as `runtime stderr: fallback: …`), while the `model=` line stays
in the engine's.

## Built-in tools & the working directory

`pi`'s built-in tools (`read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`)
operate relative to the process's **current working directory**, and the engine
spawns `pi` with cwd = the agent's **profile directory** — that is what makes
`pi` load the agent's own `.pi/*` (settings, permissions) natively. Consequences:

- Relative paths in prompts/skills resolve inside the profile dir; that's the
  right place for per-agent state (e.g. a skill writing `state/*.json`).
- Data that lives OUTSIDE the profile (a mounted repo checkout, a docs folder)
  is still reachable, but only by **absolute paths** — tell the agent the root
  in its SYSTEM.md (this is exactly how the bundled `support` agent works
  against `$AGENTS_PATH`). For tighter control, wrap access in your own typed
  tool with a pinned root.
- Standalone crucible apps can additionally point a whole turn at a checkout
  via the runtime port: `run_stateful(..., cwd=...)`. There is deliberately no
  per-agent `workdir` knob: moving the cwd away from the profile would stop
  `.pi/*` auto-loading and would auto-trust a foreign checkout's own `.pi/` —
  see the tracker before reaching for that. A folder a client names does just
  that (checked on 1.1.0: extensions in its `.pi/extensions/` and ones its
  `.pi/settings.json` names both ran): [security.md](security.md#known-limits).
- Nothing else is read into the prompt: `--no-context-files` keeps `pi` from
  picking up an `AGENTS.md` or `CLAUDE.md` in the profile, the agents directory
  or anywhere above. With `runtime.project_instructions` on, the engine adds
  those of the folder a client gave the turn (`runtimes/common/project_instructions`),
  after `SYSTEM.md` and the engine's own additions, on every runtime alike; their
  text is part of what a process is started with, so a change restarts it.

## Asking before a built-in runs

`runtime.confirm` ([creating-agents.md](creating-agents.md#asking-before-a-built-in-runs-runtimeconfirm))
names built-ins whose calls wait on a person's yes — each call the runtime
asks the engine about, which is not every call on every runtime (below). A
built-in runs
inside the runtime's process, where the engine has no door of its own, so
each driver holds the call where its runtime lets it be held, and the engine
asks through the tool gate a confirmed typed tool asks through — the same
card, people, windows and ledger (`BuiltinCallGate`). How the wait looks to
the model differs:

- **pi.** The tool bridge reads `TOOL_CONFIRM` and holds a call of one of
  those tools in pi's `tool_call` hook: it posts the call — its arguments,
  the file it names, the change an `edit` or `write` would make, the command
  a `bash` runs — to the tool server's `POST /confirm/<tool>`, with the token,
  session and proof headers of a tool call, and waits. A yes lets the call
  run; anything else blocks it, and the model reads the refusal a confirmed
  typed tool gets: `tool error: declined by the user, so the call did not
  run…`, the unanswered text (`nobody answered the confirmation in time, so
  the call did not run…`),
  `cannot be confirmed here…` (nobody to ask), the nobody-waits text, or
  `forbidden` (a tool the profile does not ask about). With the engine's
  tools off (no tool server) every such call is blocked: `tool error: <tool>
  cannot be confirmed here: there is no tool server to ask`. The model may go
  on with its turn after a no. A stopped turn aborts the post, and the
  engine withdraws the card. A turn on a gateway that puts no card up is
  nobody to ask (`cannot be confirmed here: there is nobody to ask`), judged
  before a window on the tool is read — on every runtime alike.
- **`claude`, `codex` and `antigravity`.** The adapter's own permission request is what
  waits: for a built-in in `confirm` that the allowlist permits, the engine
  puts the card up before it answers the request, and answers "allow once" on
  a yes — a longer yes is the engine's window, never the runtime's "always";
  a request that offers no "allow once" is refused unasked (`I stopped here:
  "<title>" needs a person's yes, and the runtime offered no way to allow it
  just once.`).
  On anything else it answers a rejection; a runtime that gives the turn up
  on it (Codex does, on every no) ends the turn with a note after what the
  model wrote, by how asking ended:
  `I stopped here: "<title>" was declined.`,
  `I stopped here: nobody answered whether "<title>" may run.`,
  `I stopped here: "<title>" needs a person's yes, and there was nobody to ask.`,
  `I stopped here: "<title>" needs a person's yes, and nobody waits on this turn.`
  The engine can ask only where the runtime asks it. Codex asks about every
  patch; its web search runs at OpenAI's side without asking, so
  `confirm: [web_search]` is refused at start (`runtime.confirm 'web_search'
  is never asked about on this runtime: …`). On `claude` only the calls
  Claude Code itself would ask about wait: a shell command it judges
  read-only (`ls`, `cat`, `git status`), a read or search inside the agent's
  working folder and a fetch from a host it preapproves run without the
  engine being asked; an edit or write, a command that is not read-only and
  a read outside the working folder do wait. Its question tool
  (`ask_user_confirm`) reaches the person as a form, never as a permission
  request, so naming it in `confirm` is refused at start.

The card lists every file a call names: a runtime need not show every change
(codex-acp leaves out the diff of a file over 1 MiB, a diff it cannot parse,
and the source of a move), so a file named with no change shown is a row
`File, no diff shown` and the card carries a danger marker. An edit that
replaces every occurrence of its text (Claude Code's `Edit` with
`replace_all`) says `Replaces: every occurrence`.

The log says `agent <name>: tool <tool>: asked, <outcome>` on an ACP runtime
and `built-in <tool> of agent <name>: asked, <outcome>` on pi (`allowed`,
`denied`, `unanswered`, `no_approver`, `nobody_waits`); `agent <name>: tool
<tool>: the turn was stopped while a person was asked; cancelled` when a turn
stopped mid-question; at warning, `agent <name> asked about built-in <tool>,
which its profile does not ask about; refused` and `built-in <tool> of agent
<name> needs a confirmation and there is nobody to ask` (the engine was built
without a gate — interactivity off).

## `pi` facts the engine relies on

- **Built-in tools** are exactly `read`, `bash`, `edit`, `write`, `grep`, `find`,
  `ls`, operating relative to the cwd (see above). `--tools` is a single
  allowlist over these plus extension tools and the engine's typed tools; naming
  a tool is the only way to enable it, and `--tools ""` yields no tools at all.
  Two more come with `pi`'s built-in extensions and are off unless named:
  `codemode` (model-written JavaScript in a sandbox that calls the other
  allowed tools) and `tool_search`. The engine does not offer `codemode`: a
  profile naming it is refused (`build_pi_profile`), since what it does is
  the engine's `run_python`, on every runtime and held to tools that only
  read — a script in `pi`'s process could call any tool the session has. `--tools` also takes `*` patterns and, as
  a list of only `+name`/`-name`, edits `pi`'s default selection — so the
  profile loader refuses both in `runtime.tools`: every entry names one tool,
  and the list is always the whole allowlist.
- **Skills** are `SKILL.md` capability packages the model reads on demand and drives
  via `bash` — so a skill needs `read` + `bash` in the agent's `tools`. `--skill`
  takes a path; the profile loader resolves a bare skill name to
  `<profile>/skills/<name>` before the driver sees it.
- **Images ride with the prompt; other files do not.** The RPC `prompt`,
  `steer` and `follow_up` commands take an optional
  `images: [{type: "image", data: <base64>, mimeType}]`, which is how a photo
  someone sent reaches the model. There is no equivalent channel for any other
  file type (`@file` is an argv feature of the CLI, not of RPC), so the engine
  saves those to disk and names the path in the prompt text — see
  [files.md](files.md).
- **No kind, title or plan of its own.** `pi` says only which tool a call
  is, so the driver names its kind (`read`/`ls` read, `grep`/`find` search,
  `edit`/`write` edit, `bash` execute) and takes the file from the call's
  `path`; `tool.started` has no `title` on pi, and no `plan` comes. Asked for
  tool output, a finished built-in call goes out as an `edit`'s changes
  (each `oldText` → `newText` as a diff), a `write`'s file whole, what a
  `bash` printed, or the text any other one returned — or, for a call that
  failed, what it said.
- **No web-search built-in.** `pi` provides web search as a *skill* (e.g. a
  Brave-search skill that needs an API key), not a typed tool. impi does not ship
  one yet.
- **MCP is built in, and turned off.** Since 0.99 `pi` connects MCP servers on
  its own; the engine passes `--no-mcp` (see the argv above), and its own tools
  reach the model through the tool-bridge extension.
- **Prompt-cache warming.** `pi` keeps a provider's prompt cache warm during a
  long run (`cacheWarming: "streaming"`, the default; a global setting, in
  `PI_CODING_AGENT_DIR/settings.json` — a profile's cannot change it) when it estimates at
  least $0.05 saved — extra requests while a tool waits on a person, which a
  subscription counts. `"off"` in the runtime's `settings.json` stops it.
- **What it keeps in its agent directory** (`PI_CODING_AGENT_DIR`): `auth.json`
  and `models-store.json` (the application creates both), `models.json` and
  `settings.json` when the operator writes them, and, on a crash, `crashes.json`
  — which a confined process cannot write, as it cannot write the rest.
- **`models.json` env interpolation is limited.** In `~/.pi/agent/models.json`,
  `$VAR` / `${VAR}` interpolation works only in `apiKey` and `headers` — **not**
  in `baseUrl`. A literal `"baseUrl": "$LLM_BASE_URL"` is used verbatim and every
  turn fails with `Invalid URL`; put a real URL there and keep only the secret in
  `apiKey`.
- **Packages.** `pi install <npm:|git:|https:|local>` installs extensions and/or
  skills; the engine does not depend on this, but agents can.
- **A turn ends when the runtime settles.** `agent_end` closes one run, and a
  final one (`willRetry` false) is the turn's answer only if nothing follows:
  after it `pi` may still recover an overflowed context, retry a compaction or
  run what was queued, and `agent_settled` is what says it will not. The driver
  keeps the last run's end and answers on the settle; a prompt an extension
  consumed (`disposition: "handled"` in the response) starts no run and ends
  the turn at once; a process gone between the two (its stdout closing, or the
  session closed) still answers with the run it finished; a settle with no run
  behind it is a failure, not an empty answer.
- **`pi` 1.0.4 or later.** `--no-mcp` came in 1.0.4; an older `pi` (a
  `PI_BIN` of your own) refuses it and exits at once, so every turn fails with
  `Unknown option: --no-mcp` in the error.
- **Config is baked at spawn.** `pi` reads `.pi/*` and the CLI flags when the
  subprocess starts. A changed *profile* (tools, model, system prompt
  additions, env) restarts a conversation's process on its next turn by
  itself — the runtime compares what the process was started with
  (`spawn_fingerprint`); a change to `.pi/*` or a skill's contents needs the
  idle sessions dropped (hot-reload). Either way the on-disk memory persists
  per session id.

## Interrupting and forgetting a conversation

`PiRuntime.cancel(session_id)` sends pi an `abort` and waits (10 s by default,
`cancel_grace`) for the turn to end on pi's side: pi then emits its `agent_end`,
with whatever the turn had produced, then `agent_settled`; the interrupted `run_stateful` returns that
as its result, and the session stays usable — the next turn resumes the
conversation. This is deliberately different from what happens after a turn
*timeout*, where the session is poisoned and replaced: there the engine does not
know what pi will still send; here it asked and waited for the end. If pi does
not end the turn within the grace period, the session is dropped (the turn
fails like a crashed process would) and the memory on disk is left alone, so
the next turn still resumes in a fresh process. (Checked against pi 1.1.0: an
`abort` sent while a tool call waits on the engine ends the turn within seconds,
the tool's abort signal fires so the extension's call to the engine closes, and
the same session answers the next prompt. How pi words the ending changed on
the way: 0.80 ended the final message with `stopReason: aborted`, 0.82 and later
with `stopReason: error` and the text "This operation was aborted" — the driver
reads both as a cancel, never as a provider failure.)

`PiRuntime.reset(agent, session_id)` is the opposite: end the process now and
delete `<session_dir>/<agent>/<session_id>/` — every file in it, whichever
runtime wrote it, and the directory — so the next turn starts from nothing.
An agent in a container of its own keeps its memory there, and its host is
asked to forget it as well (a `PiHostError` when the host does not answer, the
memory there kept). `has_memory(agent, session_id)` reads the same place, and
counts memory kept in a container as remembered. The layout lives in
`runtimes/common/memory` (`conversation_memory_dir` and the functions beside
it), which the cleanup CLI and the session retention (`purge_idle`) use too.

## Claude Code (ACP)

An agent with `runtime.kind: claude` runs on Claude Code, through the
[Agent Client Protocol](https://agentclientprotocol.com) adapter
`claude-agent-acp` (npm `@agentclientprotocol/claude-agent-acp`; the engine
image installs it under `/opt/acp` from the lock `deploy/acp/package-lock.json`
and puts it on `PATH`; `CLAUDE_ACP_BIN` names another). The adapter is the
program the engine starts; Claude Code itself is the native binary the
adapter's SDK ships for the image's platform, so neither a `claude`
installation nor an npm login is needed. To bump it: edit the version in
`deploy/acp/package.json`, run `make acp-lock`, rebuild the engine image. Where
the pi driver speaks pi's RPC,
this one speaks ACP over the process's stdio (`crucible/runtimes/acp`), and
most of what the engine does around a turn is the same: one process per live
conversation in the shared pool, the limits (`timeout`, `idle_timeout`,
`wrap_up_after`, the daily budgets), the envelope the flow wraps a prompt in,
a message joined to a running turn when the adapter takes steering.

**A message joined to the turn.** Claude's adapter takes steering, and the
model reads a joined message at once, not after the answer it is writing:
Claude Code stops writing and answers the message in a new message of its
own. What it had written goes out as it stands — cut where the message came
in — and the answer follows in the same turn. The adapter does not echo the
message back; the engine counts it read when the model begins a message after
it, or a tool call. A turn stopped before then hands it on to the next turn,
as on pi.

**A prompt starting with `/`.** The adapter runs some commands itself when a
prompt starts with one — `/plugin marketplace add <url>` fetches and installs
a plugin from anywhere — and Claude Code takes the rest as its own slash
commands, not as a message to the model. The driver refuses such a prompt
before it is sent (`AcpSlashCommandRefused`), whatever whitespace comes
first, and does not join a message reading as one to a running turn. A message in a
conversation is never one — the flow wraps it, the speaker's line first — so
this is about the prompt the engine passes on as written: a scheduled task's,
which runs with no conversation, and which the model may have written. Only
a call that hands the driver a person's command gets one through
(`run_stateful(as_command=True)`) — the flow's, for a person's `/` alone in
a turn that is not the conversation's first, with `runtime.session_control`
on (below). A task's prompt is refused whatever the setting.

**Modes and commands (`runtime.session_control`).** Claude's adapter offers
the modes `default` and `plan`, which ask the engine, and `acceptEdits`, which
runs an edit or a write unasked — and, where it offers them, `auto` (Claude
Code's own classifier decides) and `bypassPermissions` (nothing is asked).
`dontAsk` is not offered (`unknown_mode`). With the setting on, a client may
put the session in any of them, and the adapter's commands — its own, `/plugin
marketplace add <url>` among them, which installs code from anywhere into the
agent's home, and Claude Code's (`/compact`, `/review`, `/mcp`, …) — run when
a person sends one. In `acceptEdits`, `auto` or `bypassPermissions` the calls
the mode lets through never reach the engine: `runtime.confirm` and the
refusals of a write into the home or of one naming no file stand before none
of them; only confinement does. The allowlist of built-ins still holds: the
session is opened with only the built-ins `runtime.tools` names (the adapter's
`tools` option), in every mode, so a built-in the profile leaves out is not
there to run. What it costs, and why it is off by default:
[creating-agents.md](creating-agents.md#what-turning-it-on-costs).

**A question to the person.** `ask_user_confirm` in `tools` is Claude Code's
`AskUserQuestion`: the model asks a question with choices and waits. The
adapter puts it to the engine as an ACP form (`elicitation/create`), and
offers the tool only to a client that says it fills forms — which the engine
says when it has somebody to ask. Each question is a card in the
conversation, as pi's are (a dropdown of the choices; a question taking
several takes one pick; the free-text "Other" is not offered), the turn's
clock stands while it waits, and a question left unanswered declines the
form — the model is told the person did not answer. Only a form of a call of
the turn, of a tool the profile allows, reaches the person: the adapter's
own questions — Claude Code's offer to retry a refused request on another
model, its confirmations — are declined, since what the agent may do is the
profile's to say.

**The session.** Each conversation is an ACP session; the engine notes its
id in the store, on the conversation's record (`resume_id`, with `resume_noted_at`
after every turn; `SessionNotes`), where no process of the runtime can write,
and resumes it on the next turn (`session/resume`, or `session/load` where the
adapter has no resume), so the transcript — which
the adapter writes in the agent's home — carries on. The mode a client chose
is noted beside it (`session_mode`) and put back when a later process opens
the session. The conversation's directory under `{DATA_DIR}/sessions/` holds
nothing for a `claude` agent. With the store lost, a conversation starts a
fresh session of the adapter (its history in the chat still replayed); a
store note that cannot be written is a warning and the turn's answer stands,
one that cannot be read when the session opens fails the turn. A
transcript whose id no note names any more stays in the agent's home:
nothing the engine does deletes it — remove it by hand.

The profile's `SYSTEM.md`
is the session's system prompt: the whole of it with `runtime.system_prompt:
override` (the default), after Claude Code's own with `append`. The process's
working directory is the profile directory, as on pi; a `CLAUDE.md` there is
not read (below).

**The agent's home.** The adapter runs with `CLAUDE_CONFIG_DIR` at
`{DATA_DIR}/homes/<agent>/claude/` (0700; `runtimes/common/homes`): the
sign-in and the transcripts, which the adapter writes by its own rules.
Nothing of the engine's is in there, and nothing of one agent's reaches
another's. Every conversation of the agent runs in the same home, so its
transcripts are shared among the agent's own processes — the boundary is the
agent, not the conversation ([security.md](security.md)).

**Nothing of Claude Code's own is read.** The session is opened with
`settingSources: []`: no `settings.json` from the home or the profile
directory (the hooks, the environment and the key helper such a file may
carry), no `CLAUDE.md`. The home is the process's to write, and a settings
file there would be the model's to plant; what the engine did not hand the
agent does not exist for it. Skills, which Claude Code finds through those
same settings sources, reach it instead as a **local plugin** the engine
builds beside the home at every start of a process:
`{DATA_DIR}/homes/<agent>/claude-skills/` — a manifest named after the agent
and `skills/` with a link per skill in `runtime.skills`, nothing else (a
stale link or a planted file goes). A confined process reads the kit and
cannot write it, so what Claude Code loads from it is the engine's alone. The
skills appear to the model under the plugin's name (`<agent>:<skill>`), and
the `Skill` tool is allowed when the agent has any.

**No MCP server but the engine's.** A signed-in claude.ai account brings its
connectors — the person's mail, documents, calendar — which Claude Code
would otherwise offer the model as tools. The session keeps to the MCP
servers it names (`strictMcpConfig`), and the process runs with
`ENABLE_CLAUDEAI_MCP_SERVERS=false` besides: the agent's tools are what
`runtime.tools` lists, whichever account it signed in with.

**Tools.** `runtime.tools` is the one allowlist here too. The built-ins are
translated to Claude Code's names (`read` → `Read`, `find`/`ls` → `Glob`, …;
the table in [creating-agents.md](creating-agents.md#which-runtime)) and
handed as the session's allowed tools; the engine's typed tools reach the
model as an **MCP server at the engine's tool server** — `POST /mcp` on
`TOOL_SERVER_PORT`, MCP revision 2026-07-28 — which the session is told about
with the agent's token, the conversation's session and the proof issued for
the process as headers: the door pi's bridge posts to, and the same path
behind it (`ToolRunner`: allowlists, gateway capabilities, confirmation,
telemetry). The adapter hands the server to Claude Code over Claude Code's
stdin, so neither the token nor the proof is in the process's environment or
on its command line; confined, the process connects to the tool server's port
and binds none. (The adapter can also serve a server the engine answers on
the ACP connection itself, but only through a local listener of its own on a
random port — which confinement refuses, rightly.) Permission: the adapter runs in
its `default` mode (unless a client chose another, `runtime.session_control`,
above), which asks the client about what Claude Code's default
mode would ask a person — an edit or a write, a shell command it does not
judge read-only, a read outside the working folder — and the engine answers
from the allowlist — allowed once for the
session, or refused — so the model is never asked a permission question and
never answers one itself. A request asked on a session Claude Code started
under the conversation's (a subagent's) is answered from the same allowlist.
Whatever the allowlist says, a tool use is refused when a file it reports it
touches is in the runtime's home, or when it is a write that reports no file
(`… changes files without naming one; refused`). The check reads the paths a
tool use reports — the `Edit` and `Write` tools report theirs — so an agent
allowed `bash` can still write in the home from its shell, inside its
confinement.

**A person asked first.** A built-in named in `runtime.confirm` that the
allowlist permits waits on the engine's card before its request is answered
([above](#asking-before-a-built-in-runs)) — a subagent's request too. The
card is headed with Claude Code's name for the tool (`Bash`, `Edit`) and its
own title of the call. Only the calls Claude Code itself would ask about
wait: a shell command it judges read-only (`ls`, `cat`, `git status`), a read
or search inside the agent's working folder and a fetch from a host it
preapproves run without the engine being asked; an edit or write, a command
that is not read-only and a read outside the working folder do wait.
`ask_user_confirm` in `confirm` is refused at start: the question reaches the
person as a form, never as a permission request.

**What a call is about.** A built-in's `tool.started` carries the protocol's
kind of the call (`read`, `edit`, `execute`, … — `other` for a kind the port
has no word for), Claude Code's title for it and the files it names. Claude
Code's plan comes from `TodoWrite`, its task tools and `ExitPlanMode`, none
of which the engine's allowlist offers, so no `plan` event comes from it in
practice. Asked for tool
output (a ws service granted `tool_output`), what a built-in's updates carry
— the text it returned, a change to a file, a command's output — goes out
once each; an engine tool's result never does.

**Model and effort.** `runtime.model` is handed as the session's model option
(omit it for the adapter's default); `runtime.thinking` becomes Claude Code's
effort (`low`, `medium`, `high`, `xhigh`, `max`; `off` and `minimal` are
refused, there is no effort below low). One provider: a profile with another
`runtime.provider`, with `fallback_models` or `models`, is refused at build —
Claude Code calls Anthropic, retries on its own, and the engine's model proxy
does not reach it yet.

**Forgetting.** `reset` deletes the session on the adapter's side
(`session/delete`) and then the engine's note of it in the store — the id and
the mode a client chose — and the conversation's directory; the retention sweep and
`impi sessions delete`/`purge-idle` go the same way, opening a session for
the purpose from the agent's profile when none is live. An agent whose
profile is gone or does not load has no session to open — the note goes, the
transcript stays in the home, and the log says so.

### Signing in

A `claude` agent gets to the model one of two ways, and the engine's start-up
report (`runtime claude: claude-agent-acp <version>; …`) and `impi health` say
which each agent has:

- **A sign-in in its home** — `impi runtime login <agent>` runs Claude Code's
  own `claude auth login` with `CLAUDE_CONFIG_DIR` at that agent's home, in the
  container, with you at the terminal: a Claude subscription (claude.ai) or a
  Console account. The login lands in `{DATA_DIR}/homes/<agent>/claude/` and
  reaches no other agent — each signs in on its own. A subscription is a
  consumer agreement, and it is a person's: Claude Code puts the signed-in
  person's email in the model's context, and no setting of its own turns
  that off, so anyone the agent answers can ask whose account it runs on and
  get the address. The report warns once about both, which are yours to
  weigh; for an agent other people talk to, a key is the way in that
  carries no person.
- **A key** — `LLM_API_KEY` (or `AGENTS_LLM_API_KEY__<AGENT>`), which the
  adapter reads as `ANTHROPIC_API_KEY`; `LLM_BASE_URL` as `ANTHROPIC_BASE_URL`.
  With a key in the environment, Claude Code uses it over a sign-in.

With neither, the agent is up and every turn fails: the engine log says
`agent <name> is not logged in on its runtime: log its account in, or hand it
a key` (under `agent run failed for <session>`), the person reads the
runtime-unavailable notice ("The runtime that answers for me is not
reachable, so nothing ran…"), and the start-up report says `<agent> is not
signed in — run: impi runtime login <agent>`. A `claude` agent's process sends nothing home:
`DISABLE_TELEMETRY` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` are set in
its environment and in the image.

## Codex (ACP)

An agent with `runtime.kind: codex` runs on OpenAI's Codex, through the ACP
adapter `codex-acp` (npm `@agentclientprotocol/codex-acp` 2.16.1; the engine
image installs it under `/opt/acp` from the same lock as Claude's and puts it
on `PATH`; `CODEX_ACP_BIN` names another). The adapter starts Codex's app
server and speaks ACP on its stdio; Codex itself is the Codex CLI
(`@openai/codex` 0.178.0), a native binary in a platform package (linux x64
and arm64 in the image), so no Codex installation is needed. It is bumped as
Claude's is. The driver is the same as Claude's (`crucible/runtimes/acp`,
adapter `adapters/codex`), and so is most of what the engine does around a
turn: one process per live conversation in the shared pool, the limits, the
envelope, the session the engine notes in the store and resumes, a prompt
starting with `/` refused unless the flow hands it as a person's command
with `runtime.session_control` on, forgetting through the adapter.
A message joined to a running turn joins it only where the adapter takes
steering; otherwise it waits for the next turn (with `JOIN_RUNNING_TURNS`
the start-up report says so). What differs:

**The system prompt.** Codex takes `SYSTEM.md` after its own prompt only:
a `codex` profile says `runtime.system_prompt: append`, and `override` is
refused at start (`runtime.system_prompt 'override' is not available on this
runtime: Codex takes SYSTEM.md after its own prompt only (set system_prompt:
append)`). `impi agent add --runtime codex` and the `create_agent` tool write
it so.

**Tools.** With the shell off, Codex has one built-in that touches files —
its patch tool (`apply_patch`), which creates, changes and deletes them —
and its web search:

| in `tools` | Codex |
|---|---|
| `edit`, `write` | `apply_patch` (one tool for both) |
| `web_search` | Codex's web search — run at OpenAI's side, on only when named |
| `read`, `bash`, `grep`, `find`, `ls`, `web_fetch`, `ask_user_confirm` | refused at start |

Codex reads, lists and searches files through its shell, which the engine
keeps off, so those words have no tool here: `runtime.tools 'read' has no
tool on this runtime: Codex reads and searches files through its shell,
which the engine keeps off (its built-ins here: edit, write, web_search)`.
`web_fetch` has none either — `Codex has no tool that fetches a page; its web
search (web_search) reaches the web at OpenAI's side` — nor
`ask_user_confirm`: Codex's own question tool is not mapped to it, and the
forms it puts are declined (a form is put to the person only for a call of a
tool the allowlist names).
The engine's typed tools reach Codex as the MCP server at the tool server,
as on `claude` — `POST /mcp`, MCP revision 2026-07-28, which Codex speaks
with its `mcp_2026_07_28` feature on. Codex's code mode (`exec`) is still
there, and calls only the tools that are left.

**What Codex runs with.** Its settings reach it as one JSON object in its
environment (`CODEX_CONFIG`), merged over whatever a session would read
otherwise: the shell, unified exec, sleep, the browser, computer use, apps,
image generation, `view_image`, hooks, plugins and tool suggestions are off;
web search is `disabled` unless the profile names `web_search`; a project's
`AGENTS.md` is not read (`project_doc_max_bytes = 0`); Codex's bundled skills
are off. The session runs in mode `read-only`, which asks the engine about
every write: the engine answers from the allowlist, so `runtime.tools` is the
one gate, as on `claude` — unless a client chose another mode
(`runtime.session_control`, below). `NO_BROWSER=1` is set: nothing in an agent's
process opens a browser to sign in.

**Modes and commands (`runtime.session_control`).** Codex's adapter offers
`read-only`, the one mode that asks the engine before a write, and
`workspace-write` (a write inside the workspace runs unasked), `agent` (only
what Codex's own review calls unsafe is asked) and `agent-full-access`
(nothing is asked). With the setting on, a client may put the session in any
of them — in the three that do not ask, the allowlist, `runtime.confirm` and
the refusals of a write into the home or of one naming no file stand before
none of Codex's writes, only confinement does (checked: in `agent` Codex
wrote a file with no permission request). The allowlist goes too because
Codex's patch tool is always there: what kept an agent without `edit` or
`write` from writing was the engine refusing the request, and no request
comes. The shell stays off whatever the
mode: it is a setting of `CODEX_CONFIG`, not a mode. Codex's commands run
when a person sends one, with their side effects: `/logout` signs the
agent's account out (every conversation of the agent's, until `impi runtime
login` again), `/status` prints the account's email, plan, session id and
credits into the conversation, `/mcp` reconnects servers, `/review` and
`/compact` spend tokens; the list Codex sends also carries the skills cached
in its home (`$openai-templates:*`). What it costs, and why it is off by
default: [creating-agents.md](creating-agents.md#what-turning-it-on-costs).

**Subagents are not gated.** Codex starts subagents of its own for a task
(`collaboration.*`) and has no switch to keep it from doing so. A
subagent's write is asked about like any other and answered from the same
allowlist — the process is the conversation's, whoever in it asks. A
refused write of a subagent does not end the turn, and the parent may wait on
its subagent for a while (about two minutes) before it goes on.

**A refused write ends the turn.** Codex's adapter answers a refused write
by giving the turn up. The engine then ends every call still open as failed
(the refused one among them, a failed step in the trace), and the person
reads what the model had written, then `I stopped here: "Edit files" is not
something this agent is allowed to do.` — the request in Codex's own words.
The turn's outcome is `replied`; the log says `agent <name>: the runtime gave
the turn up after a refused tool use (I stopped here: "Edit files" is not
something this agent is allowed to do.)`. Name `edit` or `write` in `tools`
for an agent that is to change files.

**A person asked first.** With `edit` or `write` in `runtime.confirm` —
both are the patch tool, so either names every patch — each patch the
allowlist permits waits on the engine's card before its request is answered
([above](#asking-before-a-built-in-runs)): headed `wants to run apply_patch.`,
Codex's title of the request, the changes as a diff. Codex waits for the
answer (two minutes were checked; `INTEGRATIONS_UI_TIMEOUT` is 90 s by
default). A no of any kind ends the turn as a refused write does, with the
note that says why — `I stopped here: "Edit files" was declined.`, say — and
a memoryless run (no conversation to ask in) has nobody to ask. A subagent's patch
is asked about the same way. The card lists every file the patch names —
Codex leaves out the diff of a file over 1 MiB, of a change whose diff it
cannot parse, and the source of a move, so those are rows `File, no diff
shown` under a danger marker. `web_search` in `confirm` is refused at start:
`runtime.confirm 'web_search' is never asked about on this runtime: Codex
runs its web search at OpenAI's side without asking the engine (take it out
of confirm, or out of tools)`. Codex may send the change as tool output
before the request is answered; a patch then declined ends with
`tool.finished` `ok: false`.

**The agent's home.** The adapter runs with `CODEX_HOME` at
`{DATA_DIR}/homes/<agent>/codex/` (0700): the sign-in, Codex's state
databases and the transcripts. As on `claude`, every conversation of the
agent runs in that one home, so the boundary is the agent
([security.md](security.md)). `~/.codex` is never read or copied.

**Nothing of Codex's own is read.** Before every start of a process the
engine removes from the home what Codex would read there as its own:
`config.toml` (whose `notify` runs a program after every turn, and which may
start MCP servers or name other model providers), the `.env` Codex loads
beside it (another endpoint, another key), `AGENTS.md`,
`AGENTS.override.md`, `hooks.json`, `skills/`, and a key Codex stored when it
signed in with one (below). The home is the process's to write, so whatever
such a file holds may be the model's planting. The agent's skills reach
Codex as the skills of a directory the session is opened with
(`additionalDirectories`): `{DATA_DIR}/homes/<agent>/codex-skills/`, with a
link per skill in `runtime.skills` under `.agents/skills/` and nothing else,
rebuilt at every start — readable to a confined process, not writable.
Codex's `HOME` is that same home, so it finds none of the engine's user's
own skills (`~/.agents/skills`); `.agents/` is removed from the home before
every start too.

**A project's skills come along.** Codex also takes the skills of the folder
a session works in — `.agents/skills/` and `.codex/skills/` from the folder
up to the project's root — and no setting of Codex's turns that off. A
folder a client names (`cwd`, within the roots the operator gave the service)
is such a folder: the model sees the names and descriptions of the project's
skills, and Codex puts a skill's text into the turn when a message names it
as `$<skill>`. The project's `AGENTS.md` and its `.codex/config.toml` are not
applied by Codex (`runtime.project_instructions` has the engine add the first). Give a client roots only over folders whose contents you would hand
the agent anyway — it reads and edits their files.

**No write into the runtime's home.** On every runtime on an ACP adapter
(`claude` too), a tool use that names a file in the runtime's own home
is refused whatever the allowlist says: the log says `agent <name>: tool
apply_patch names a file in the runtime's own home; refused`. A write that
names no file is refused too (`… changes files without naming one`). The rule
holds for the tool uses that report the paths they touch — Codex's patch
tool, Claude Code's `Edit` and `Write`; a `claude` agent allowed `bash` can
still write there from its shell, inside its confinement.

**Model and effort.** Codex calls OpenAI alone: `runtime.model` is an
OpenAI model's name (omit it for the adapter's default), `runtime.provider`
is left out or says `openai`, and a model a conversation is entitled to is
`openai/<model>`. `runtime.thinking` becomes Codex's reasoning effort (`low`,
`medium`, `high`, `xhigh`, `max`); the rest is refused as on `claude`:
`thinking: off` or `minimal`, `loop_guard`, `fallback_models`, `models`,
`budget.tokens_per_turn`, another provider (`runtime.provider 'X': this
runtime calls openai alone (leave it out, or name it)`). Like a `claude`
agent, a `codex` agent cannot run in a container of its own yet.

**Deltas.** For a ws service that asked for them, the text as it is written
(`agent_message_chunk`) and the reasoning (`agent_thought_chunk`) go out as
deltas; Codex on a ChatGPT account may send no reasoning at all. A patch's
`tool.started` carries its kind, Codex's title and the files it names; asked
for tool output, the patch's changes go out as `tool_output` frames. Codex
sends no plan.

**Notifications the engine does not handle.** Codex's adapter sends some
of its own (`quota/status_update`, say). They are dropped quietly, at debug
level, where the protocol library logged each as an error with a traceback.
A call Codex announces as already failed — its MCP client failing to start,
say — ends where it began, instead of staying open in the trace.

### Signing in to Codex

A `codex` agent gets to the model one of two ways, and the start-up report
(`runtime codex: codex-acp <version>; <agent>: a ChatGPT sign-in`, or
`<agent>: an API key`) and `impi health` say which each agent has:

- **A ChatGPT sign-in in its home** — `impi runtime login <agent>` runs
  Codex's own `codex login` with `CODEX_HOME` at that agent's home, with you
  at the terminal. Where no browser opens — in a container, or on a host with
  neither `DISPLAY` nor `WAYLAND_DISPLAY` that is not macOS — it adds
  `--device-auth`: open the URL it prints and type the code it shows (ChatGPT
  may need device-code login turned on in the account's security settings).
  The login lands in `{DATA_DIR}/homes/<agent>/codex/` and reaches no other
  agent. A personal ChatGPT account answers as the person who signed in,
  under that account's terms rather than an API agreement; the report warns
  once (`signed in with a personal ChatGPT account, …`).
- **A key** — `LLM_API_KEY` (or `AGENTS_LLM_API_KEY__<AGENT>`), which the
  adapter reads as `OPENAI_API_KEY`; `LLM_BASE_URL` as `OPENAI_BASE_URL`.

**With both, Codex uses the sign-in** and never the key — the opposite of
Claude Code, which uses the key over a sign-in. The report and `impi health`
warn: `<agent> has both a ChatGPT sign-in and a key: codex uses the sign-in
and never the key — remove one of the two`.

**A key Codex stored is dropped.** Signed in with a key once, Codex stores it
in its home (`auth.json`, `auth_mode: apikey`) and from then on prefers the
stored key to the one in its environment — so a key changed or withdrawn
would never reach it. Before every start the engine removes that file when
its `auth_mode` says `apikey` (only that field is read); a ChatGPT sign-in is
never touched. A stored key with none handed now is warned about: `<agent>
holds a key it signed in with earlier, but none is handed to it now: the
stored key is dropped at its next start — hand it a key (LLM_API_KEY, or
AGENTS_LLM_API_KEY__<AGENT>) or run: impi runtime login <agent>`.

With neither, the agent is up and every turn fails: the log says `agent
<name> is not logged in on its runtime: log its account in, or hand it a key`,
the person reads the runtime-unavailable notice, and the report says `<agent>
is not signed in — run: impi runtime login <agent> (or hand it a key:
LLM_API_KEY, or AGENTS_LLM_API_KEY__<AGENT>)`. A missing adapter is `runtime
codex: codex-acp is not installed, or not on PATH (CODEX_ACP_BIN) — <agents>
will not answer`.

## Antigravity (ACP)

An agent with `runtime.kind: antigravity` runs on Google's Antigravity CLI,
`agy`, which speaks ACP itself (`agy acp`): there is no adapter package. The
engine image has it only when built with `WITH_ANTIGRAVITY=1`
([installation.md](installation.md#antigravity-in-the-image)), pinned at 1.5.32;
`ANTIGRAVITY_BIN` names another. It is a closed binary under Google's terms.
The driver is the one `claude` and `codex` agents run on
(`crucible/runtimes/acp`, adapter `adapters/antigravity`), and what the engine
does around a turn is the same. What differs:

**The agent is a file.** Antigravity takes no system prompt and no list of
tools with a session; both belong to an *agent definition*, which the process
is told to run by name. The engine writes one before every start, in
`{DATA_DIR}/homes/<agent>/antigravity-skills/.agents/agents/`: `SYSTEM.md` in
place of Google's prompt, the built-ins the profile names, the directory the
agent works in, and its skills as a list — name, file, description — the model
reads from. It holds no secret, and a confined process can read it and not
write it. (The program keeps the engine's tool token in its own files:
[security.md](security.md).) Asked to run an agent it cannot find, `agy` runs its own, with every
tool it has, and says nothing; the engine tells the two apart by the commands
the session lists and refuses such a session (`the runtime did not take the
agent it was given`).

**The system prompt** is `override`, the default. `append` is refused: it
would put Google's own prompt around `SYSTEM.md`.

**Tools.** The shell is off, as on `codex`:

| in `tools` | Antigravity |
|---|---|
| `read`, `edit`, `write` | `read_file`, `edit_file`, `write_file` |
| `web_search` | `search_web` — run at Google's side, never asked about |
| `bash`, `grep`, `find`, `ls`, `web_fetch`, `ask_user_confirm` | refused at start |

A skill needs `read`: a profile with skills and no `read` is refused. The
runtime adds tools of its own that no list removes: `manage_task`, which looks
after background tasks (there are none without a shell), and, for an agent
with engine tools, `list_resources` and `read_resource`, which read what an MCP
server offers (the engine's offers no resources). The engine's typed tools
reach it as on the others, at `POST /mcp`, each declared to the model by name.

**The session is opened in the engine's directory, not the project's.**
Antigravity runs the commands of `.agents/hooks.json` in the directory a
session is opened in, and of the repository around it, without asking anyone.
An agent allowed to write could plant one and have a shell. So the session is
opened beside the definition, in a directory the engine made a repository of
its own, and the working directory is told in the prompt; the file tools take
absolute paths. That directory is cleared before every start, a write into it
is refused whatever `runtime.tools` says, and a confined process could not make
one. The project's hooks, `AGENTS.md`, `GEMINI.md`, skills and
plugins are not read by it (`runtime.project_instructions` has the engine add the
text of `AGENTS.md`).

**What it asks.** By default Antigravity reads its session's directory, and
reads and writes anything under `/tmp`, without asking. The engine's settings
have it ask about every file, command and MCP call; the engine answers from
`runtime.tools`, or puts the call to a person where `runtime.confirm` names it.
Those settings hold in every mode it offers (`default`, `accept-edits`, `auto`,
`plan`), so `runtime.session_control` takes no gate away here.

With `edit` or `write` in `runtime.confirm`, the card says what this runtime's
calls do that their diff does not: an edit replaces **every** occurrence of the
old text, always, and a write that adds to the end of a file is shown by its
arguments, not as the file written whole.

**A conversation goes on in a copy.** A session resumed keeps the prompt and
the tools it was opened with, whatever the profile says now. Each new process
therefore copies the session (`session/fork`), which takes the present ones and
remembers the conversation, and the engine deletes the one copied. Deleting is
`agy conversations clean`, run as confined as the agent is; the engine removes
the transcript that leaves behind. Forgetting a conversation goes the same way, with no session
opened for it. A session that could not be deleted is said in the log (`session
<id> was not deleted: …`) and stays in the home.

**A refused call ends the turn**, without a word from the model: the person
reads `I stopped here: "File notes.txt" is not something this agent is allowed
to do.` A failed model call, which `agy` writes as if it were the answer, fails
the turn: `the model call failed: …`.

**Model and thinking.** `runtime.model` is a name `agy models` lists, run with the agent's
home, where the sign-in is: `HOME={DATA_DIR}/homes/<agent>/antigravity agy
models`. A name there may carry a level (`…-high`); leave it off and set
`runtime.thinking`. The ones
Google serves of other makers are among them. `runtime.thinking` is `low` to
`max`, and each model has its own levels: one it has not is refused as the
session opens, by name.

**A message during a turn** waits for the next one.

**The agent's home** is `{DATA_DIR}/homes/<agent>/antigravity/` (0700), the
process's `HOME`, under confinement too: `agy` finds its files no other way.
The sign-in, the state and the transcripts are in it, shared by the agent's
conversations. Before every start the engine removes what `agy` would read
there as its own — `.gemini/config/`, `GEMINI.md`, `AGENTS.md`, `.agents/`,
skills, plugins, hooks, MCP servers — and writes its settings.

**Updates.** Run in a terminal, `agy` replaces its own file with a newer
version. In the image it cannot: the file is not the process's to write. On a
host of your own, point `ANTIGRAVITY_BIN` at a copy only root may write if the
version is to stay put.

### Signing in to Antigravity

- **A Google sign-in in its home** — `impi runtime login <agent>` prints a link
  and takes the code Google shows. The login is a file in that agent's home;
  the desktop's keyring is not used, and your own `~/.gemini` is never read.
  Google's terms allow running the program through ACP, and do not allow
  sharing an account between people: a sign-in fits an agent that answers its
  owner alone, and the start-up report says so.
- **A key** — `LLM_API_KEY` or `AGENTS_LLM_API_KEY__<AGENT>`, a Gemini API key,
  handed to the process as `GEMINI_API_KEY` (`LLM_BASE_URL` as
  `GOOGLE_GEMINI_BASE_URL`). With both, the key is used.

The report reads `runtime antigravity: agy <version>; <agent>: a Google
sign-in`, or `<agent> is not signed in — run: impi runtime login <agent> …`.
Whether there is a sign-in is told by the file's being there: one Google has
since withdrawn shows on the first turn, as `is not logged in on its runtime`.

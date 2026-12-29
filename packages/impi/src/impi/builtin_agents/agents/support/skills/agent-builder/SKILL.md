---
name: agent-builder
description: Scaffold, wire, and reload an impi agent under $AGENTS_PATH. Use when the operator asks to create a new agent, add an agent, or change an existing agent's profile (agent.yaml, SYSTEM.md, tools, skills, provider/model).
---

# Building an impi agent

An agent is a directory under `$AGENTS_PATH/agents/<name>/` plus a chat-platform
bot account and its token in the engine `.env`.

**Preferred path (Mattermost):** call the `create_agent` tool — it provisions the
bot account, scaffolds the profile, and stores the token in one confirmed step
(see section 3). Then refine `SYSTEM.md` and `agent.yaml` with the file
tools. Fall back to the manual flow below only when `create_agent` is missing
from your tools or reports that no admin token is configured.

Always use **absolute paths** and only write under `$AGENTS_PATH`.

The human reference is `$IMPI_ROOT/docs/creating-agents.md` (and
`configuration.md` for the `.env` keys) — read it when you need more than this
skill gives.

## 1. Create the profile

```
$AGENTS_PATH/agents/<name>/
  agent.yaml                 # machine config (below); `name` MUST equal <name>
  SYSTEM.md                  # personality / instructions (any language)
  skills/<skill>/            # optional private skills (see skill-authoring)
```

`agent.yaml`:

```yaml
name: <name>                 # MUST equal the directory name
display_name: <Display Name>
role: <short-role>
description: <one line>
# headless: false              # optional; true = no gateway, no token: reached only when another agent hands it a task
runtime:
  # kind: pi                 # optional; the runtime: pi (the default, DEFAULT_RUNTIME), claude
  #                          #   (Claude Code), codex (OpenAI's Codex) or antigravity (Google's) — see "Which runtime" below
  # system_prompt: override  # optional; SYSTEM.md in place of the runtime's own prompt (default), or
  #                          #   `append`: after it — drifts with the runtime's version; keep override for an agent you measure
  #                          #   (codex: append only; antigravity: override only)
  provider: openai-codex     # optional; omit to inherit the engine default
  model: gpt-6.1-sol         # optional; omit to inherit the engine default — but a
                             # provider needs a model, here or in DEFAULT_MODEL
  # fallback_models: [other-provider/other-model]   # optional; when the model is down
  # fallback_on: ['There are no healthy deployments']  # optional; error texts that move the turn on too (the default)
  # models: [openai/gpt-5-mini, {model: openai/gpt-5, credential: connection:openai}]
  #                          # optional; models a conversation may be entitled to beside the agent's own — the
  #                          #   application picks one per conversation; `credential: connection:<provider>` = the
  #                          #   person's own account, through the engine's model proxy (MODEL_PROXY_ENABLED)
  timeout: 180               # seconds of active time per turn (waiting on a person does not count)
  # idle_timeout: 120        # optional; seconds without a word from the model before the turn is stopped as stalled
  # wrap_up_after: 0         # optional; active seconds after which the model is told once to round off (below timeout)
  # loop_guard: true         # optional; refuse a call repeated 4 times, warn on the same answer 4 times, 40 calls a turn
  #                          #   (or {repeat: 4, same_result: 4, calls: 40}; 0 turns a rule off). Off by default
  # budget: {tokens_per_turn: 20000, tokens_per_day: 500000, usd_per_day_per_person: 1}
  #                          # optional; what the agent may spend at the model — a turn is told to round off and then
  #                          #   stopped at tokens_per_turn, a day's rules (UTC) let no turn run once spent (budget_spent)
  # thinking: medium         # optional; off | minimal | low | medium | high | xhigh | max — lower it when answers get truncated
  tools: [read, bash]        # the ONE allowlist (see "Tool gating")
  # confirm: [bash]          # optional; built-ins of `tools` a person is asked about before a call (on claude: the calls Claude Code asks about; see "Tool gating")
  # session_control: false   # optional; claude/codex/antigravity only: a client may choose the runtime's session mode and run its
  #                          #   own /commands. Off by default; never turn it on without saying its cost (see "Tool gating")
  # tools_in_channels: [...]   # optional; a channel or a thread, on any gateway, gets only these of `tools` ({except: [...]} too)
  # tools_by_gateway:        # optional; an agent on several gateways allowed less on one:
  #   slack: [read]          #   a gateway named here gets only these of `tools`, or
  #   http: {except: [bash]} #   all but these; one not named gets them all
  # tools_by_credential:     # optional; a conversation whose model runs on the person's own account
  #   connection: [read]     #   (`connection`) or the deployment's key (`platform`) gets only these (same forms)
  skills: [<name>, registry:<name>]   # private, and/or from the shared library
  # confinement: agent        # optional; conversation (default) | agent | off
  # confinement_write: [/srv/reports]   # optional; paths beyond its own
  # network_ports: [8080]      # optional; TCP ports beside RUNTIME_NETWORK_PORTS it may connect to
  # trusted_agents: {jira: {secrets: [jira_token], connections: [jira], context: conversation, outlives_turn: false}}
  #                            # optional; agents asked with no card, as the person, with what each is handed;
  #                            # outlives_turn: true lets a task not awaited go on after the asker's turn
  # delegation_session: per_task  # optional; per_conversation = one session per asking conversation for tasks handed to it
                                  # (its memory outlives the asker's; an application starting a conversation over forgets both)
  # shared_dirs: [crm-code]    # optional; directories shared with every agent naming the same —
                               #   the process gets $AGENT_SHARED_DIR__CRM_CODE; every agent naming it reads all of it
```

Keep `SYSTEM.md` short and concrete: who the agent is, its scope, and its
house rules. It is the agent's true personality — write it in whatever language
the agent should think in.

### Which runtime

There are four runtimes: pi (the default, or what `DEFAULT_RUNTIME` says),
`claude`, `codex` and `antigravity` (below), and the engine runs all four side by side.
`runtime.kind: claude` runs the agent on Claude Code through its ACP adapter
instead of pi; everything else in the profile is the same. Say what changes
before writing one:

- the model is Claude's (`runtime.model: opus` — an alias or a full model id;
  omit it for the adapter's default); `provider` is left out or `anthropic`. The deployment's
  `DEFAULT_PROVIDER`/`DEFAULT_MODEL` describe its default runtime and are NOT
  applied to this agent;
- it has to be signed in on its own: the operator runs `impi runtime login
  <name>` (a Claude subscription or Console account, kept in that agent's
  home) or sets `AGENTS_LLM_API_KEY__<NAME>` (read as `ANTHROPIC_API_KEY`).
  For an agent other people talk to, recommend the key: on a personal
  subscription Claude Code puts the signed-in person's email in the model's
  context, and anyone the agent answers can ask for it.
  Until then the agent is up and every turn fails: the log says `agent <name>
  is not logged in on its runtime: log its account in, or hand it a key`, the
  person reads "The runtime that answers for me is not reachable, so nothing
  ran" — the start-up report and `impi health` say so and name the command;
- it refuses, at start, `loop_guard`, `fallback_models`, `models`,
  `budget.tokens_per_turn`, `thinking: off`/`minimal` and another `provider`
  — leave them out of a `claude` profile;
- the built-ins in `tools` keep the engine's names (`read`, `bash`, `find`,
  …); the adapter translates them to Claude Code's (`Read`, `Bash`, `Glob`,
  …). `web_search` and `web_fetch` exist here and not on pi;
  `ask_user_confirm` is Claude Code's question tool — a question with
  choices, each a card the turn waits on;
- no container of its own and no `impi escape` yet: it runs in the engine's
  process. Moving a pi agent that had a container to `claude` leaves its
  `AGENTS_HOST_TOKEN__<AGENT>` in `.env`, and the agent is not started until
  the operator removes that line (the log says so; the other agents run).

`runtime.kind: codex` runs it on OpenAI's Codex through its ACP adapter. It
shares the `claude` rules above (its own sign-in, no container, the same
refusals of `loop_guard`, `fallback_models`, `models`,
`budget.tokens_per_turn`, `thinking: off`/`minimal`), with its own:

- `runtime.system_prompt: append` is REQUIRED — `override` (the default) is
  refused at start: `runtime.system_prompt 'override' is not available on
  this runtime: Codex takes SYSTEM.md after its own prompt only (set
  system_prompt: append)`;
- the model is OpenAI's; `provider` is left out or `openai` (another:
  `this runtime calls openai alone`); a conversation's model is
  `openai/<model>`; `thinking` low…max is Codex's reasoning effort;
- the built-ins are few: `edit` and `write` (both Codex's patch tool,
  `apply_patch`) and `web_search` (on only when named). `read`, `bash`,
  `grep`, `find`, `ls`, `web_fetch`, `ask_user_confirm` are refused at start
  (`runtime.tools 'read' has no tool on this runtime: Codex reads and
  searches files through its shell, which the engine keeps off …`; for
  `web_fetch`, Codex fetches no page but through its web search; for
  `ask_user_confirm`, Codex's own question tool is not mapped to it). Say so
  before writing one: such an agent reads through the engine's tools, and a
  skill's scripts have no shell. A write the profile does not allow ends the
  turn — the person reads `I stopped here: "Edit files" is not something
  this agent is allowed to do.`;
- signing in: `impi runtime login <name>` (a ChatGPT account; in the
  container it prints a URL and a code to type there — ChatGPT may need
  device-code login turned on in the account's security settings) or
  `AGENTS_LLM_API_KEY__<NAME>` (read as `OPENAI_API_KEY`). ONE of the two:
  with both, Codex uses the sign-in and never the key (Claude the opposite),
  and the start-up report warns. A personal ChatGPT account answers under
  that person's terms — for an agent other people talk to, recommend the key;
- Codex starts subagents of its own; nothing turns that off, and their
  writes are answered from the same allowlist.

`impi agent add --runtime codex` and `create_agent` write `system_prompt:
append` and `tools: [write]`; keep both when you edit the profile.

`runtime.kind: antigravity` runs it on Google's Antigravity CLI (`agy`), which
the engine's image has only when built with `WITH_ANTIGRAVITY=1` — ask the
operator before you choose it. Its own home, no container, and:

- `SYSTEM.md` is the whole prompt: leave `system_prompt` out (`append` is
  refused at start);
- the built-ins are `read`, `edit`, `write` and `web_search`; the shell is off,
  so `bash`, `grep`, `find`, `ls`, `web_fetch` and `ask_user_confirm` are
  refused. A skill needs `read`, and its scripts cannot run;
- `model` is a name `agy models` lists, `provider` left out or `google`,
  `thinking` a level that model has;
- it answers once signed in — `impi runtime login <name>`, a link and a code to
  paste back — or on a Gemini API key in `AGENTS_LLM_API_KEY__<NAME>`; with
  both, the key is used. Google's terms do not allow sharing an account: for an
  agent other people talk to, recommend the key.

## 2. Tool gating

`runtime.tools` is the ONE allowlist over the runtime's built-ins (`read`,
`bash`, `edit`, `write`, `grep`, `find`, `ls` — on `claude` also `web_search`,
`web_fetch`, `ask_user_confirm`; on `codex` only `edit`, `write`, `web_search`; on
`antigravity` those and `read`),
the agent's extension tools (pi), and the
engine's typed tools. Naming a tool is the only way to enable it; an empty list = no tools.
Names only: an entry with `*`, or one starting with `+`/`-` (which `pi` would
read as a pattern or as an edit of its own defaults), makes the profile fail to
load. `pi`'s built-in MCP is turned off for every agent (`--no-mcp`): an
`mcp.json` in a profile does nothing, and an agent gets no MCP server's tools.
Every tool also carries `destructive` (true unless its author said otherwise;
the engine's widgets, listings and reads say false, an MCP tool follows its
trusted server's hint): not a gate of the engine's — it confirms by
`requires_confirmation` — but the word an application's own auto-approval may
rely on; a tool that says nothing is never let through without a person.
`runtime.tools_by_gateway` narrows the list per gateway (`mattermost`, `slack`,
`ws`, `http`, `mcp` — the library's gateway, which impi does not run — or
`delegation` for the turns on a task another agent handed on):
a subset of `tools` for the gateway named — or `{except: [names]}`,
everything but those, the form to take a few tools away from one gateway without
repeating the list — the whole list for one not named; a name the agent's list
lacks (in a list or an `except`), or a gateway that is not one of those,
fails the profile. A tool refused with `not available in this
conversation` on one gateway and fine on another is this map.

**Asking before a built-in runs: `runtime.confirm`.** A typed tool asks by its
own declaration; a built-in asks when the profile lists it in
`runtime.confirm` — a subset of `tools`, e.g. `confirm: [bash, edit]`. A
call of such a tool that the runtime asks the engine about then waits on the
card a confirmed typed tool puts up — on pi every call, on `antigravity` every read, edit and write, on `codex` every
patch, on `claude` only the calls Claude Code itself would ask about (below):
headed `wants to run <tool>.` (the runtime's own name: `bash` on pi, `Bash` on
`claude`, `apply_patch` on `codex`, `write_file` on `antigravity`), showing a change as a diff, a written file
as its path and first lines, a command as the line it runs, every file a
change names (one whose diff the runtime did not show as `File, no diff
shown`, marked dangerous); the same
approvers (`TOOL_APPROVERS`), expiry (`INTEGRATIONS_UI_TIMEOUT`) and "allow
for…" windows (`TOOL_MAX_GRANT_S`). Recommend it for a shell or file edits an
agent should have but not use unseen — and say that a confirmation is per
tool: `confirm: [edit]` with `bash` unasked still lets the shell change files.
What fails:

- `runtime.confirm must be a list of tool names`, `runtime.confirm has an
  empty tool name`, `runtime.confirm names 'X', which runtime.tools does not:
  …` — the profile does not load; add the tool to `tools` or drop it here.
- `runtime.confirm 'X' is not a built-in tool of this runtime: a typed tool
  asks by its own declaration, …` — the agent is not started. Built-ins: pi
  `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`; `claude` those plus
  `web_search`, `web_fetch`, `ask_user_confirm`; `antigravity` `read`, `edit`,
  `write`, `web_search`; `codex` only `edit`, `write`,
  `web_search` — and there `edit` and `write` are both the patch tool, so
  either asks about every patch.
- `runtime.confirm 'X' is never asked about on this runtime: … (take it out
  of confirm, or out of tools)` — the agent is not started (the reason in the
  log and `impi health`; a reload keeps the profile that ran): the runtime
  runs that built-in without asking the engine. `web_search` on `antigravity` and `codex`
  (Codex runs its web search at OpenAI's side), `ask_user_confirm` on
  `claude` (the question reaches the person as a form). Don't write either.
- On `claude` the other built-ins are accepted, but only the calls Claude
  Code itself would ask about wait: a shell command it judges read-only
  (`ls`, `cat`, `git status`), a read or search inside the agent's working
  folder and a fetch from a host it preapproves run without the engine being
  asked; an edit or write, a command that is not read-only and a read outside
  the working folder do wait. Say exactly that — don't promise a card before
  every command or every read.
- It needs `INTEGRATIONS_ENABLED=true` and a gateway where someone can click.
  Unlike a confirmed typed tool, the built-in is NOT dropped where nobody can
  be asked (interactivity off, a turn nobody waits in, a memoryless run with
  no conversation, an MCP `read` token): the agent keeps it and every call
  the runtime asks about is refused. On `codex` and `antigravity` any no ends the turn (`I stopped here: "Edit files" was
  declined.`).

**A project's instructions: `runtime.project_instructions`.** `true` tells the
agent, in its system prompt, what the `AGENTS.md` and `CLAUDE.md` of the folder
a client gave the conversation say (`cwd`, on ws and http alone). Off by
default, any runtime; the setting runs nothing of the project. Say the cost before you
turn it on: whoever writes those files steers the agent, and an agent allowed to
write in the folder can change them itself. On `pi`, say too that a folder a
client names runs its own `.pi/` extensions, with this setting or without it.

**The runtime's modes and commands: `runtime.session_control`.** `true` (on
`claude`, `codex` or `antigravity`; `pi` refuses it at start: `runtime.session_control: this
runtime has no session modes or commands of its own to hand a client …`;
anything but `true`/`false` fails the profile) lets the agent's clients choose
the runtime's session mode — a `set_mode` frame on ws, `POST
…/conversations/{conversation}/mode` on http, `session_modes` and
`runtime_commands` events in the journal — and run the runtime's own
commands: a person's message that starts with `/`, alone in its turn, goes
to the runtime as written, on every gateway (on Slack and Mattermost only if
the platform delivers it rather than taking it as its own slash command) —
except on the conversation's first turn, where it reaches the model as text
with the history replayed. A scheduled `prompt` task starting with `/` is
refused either way. The chosen mode is remembered for
the conversation until a reset. Off by default.

Never write it, or suggest it, without saying what it costs first —
`$IMPI_ROOT/docs/creating-agents.md` "What turning it on costs":

- in a mode that does not ask — `acceptEdits`, `auto`, `bypassPermissions` on
  `claude`; `workspace-write`, `agent`, `agent-full-access` on `codex`; none on `antigravity` —
  `runtime.confirm` and the refusals of a write into the runtime's home or of
  one naming no file stop applying to that session; only confinement holds
  (Codex's shell stays off: a setting, not a mode). A `claude` session still
  has only the built-ins `runtime.tools` names; on `codex` the allowlist stops
  holding for writes — its patch tool is always there, so an agent allowed
  neither `edit` nor `write` writes all the same;
- commands run as the runtime has them, unfiltered: `/plugin marketplace
  add` installs code from anywhere, Codex's `/logout` signs the agent's
  account out, Codex's `/status` prints the account's email, plan and
  credits into the conversation, `/review` and `/compact` spend tokens;
- anyone who can write to the agent runs commands, and any ws service or
  http caller allowed the agent sets modes — the engine decides nothing
  about who; whatever a gateway takes for a person's message counts: a
  Mattermost incoming-webhook post, a model posting as the person through a
  connected account or an MCP server, an MCP client's message.

Recommend it only for an agent on the operator's own machine or behind a
client they trust, never for an agent many people talk to in a chat, and
pair it with `confinement: conversation` or `agent`, never `off`. Each entry
into a mode that does not ask is a WARNING in the engine log.

**Tables and charts** need nothing in the profile: an agent writes plain
Markdown. A Markdown table is drawn as a table on Mattermost and on Slack (up
to 20 columns, 100 rows counting the header and 10 000 characters of cells
there; a larger one becomes a list). A chart is a markvis 2 block — a fenced
```` ```chart ```` block with `type: bar|line|area|pie`, `title`, `x`, `y`,
optional `series`/`unit`, a blank line, then CSV (or a GFM table) with a header
row (several series in long form, one row per x and series value). Slack draws
those four types with at most 12 series (a pie: 12 segments), 20 x values,
labels cut to 20 characters and the title to 50 — two charts a message, a
third starts another; any other type, or a chart past those limits, is shown
as its title and a table of the numbers, a malformed block as `_chart not
drawn: E_…_` and the table. Mattermost shows a chart as its title and the
table; ws/http/mcp pass the Markdown through for the program to draw. This is
the agent's reply: a message it sends elsewhere with `send_message` gets the
chart as a table on Mattermost and goes as text on Slack.
The Slack hint tells the agent the format (`docs/creating-agents.md`
"Tables and charts").
**Skills need `read` + `bash`** to function on `pi` and `claude` (the model
reads `SKILL.md` and runs its scripts). On `antigravity` `read` alone is needed,
and its scripts have no shell. On `codex` neither is needed — both are
refused there: Codex hands the model the skill, and its scripts have no shell.

The engine silently drops a typed tool whose capability the agent's setup lacks,
and logs why. Common cases:

| Tool | Needs |
|---|---|
| `create_channel`, `invite_to_channel`, `read_channel`, `send_message`, `get_channel_members` | a gateway with an admin client (Mattermost) |
| `ask_user_buttons`, `ask_user_select`, `open_form`, `open_screen` | `INTEGRATIONS_ENABLED=true`, and a gateway someone can click back from (not `http`) |
| `create_agent`, `install_skill`, `remove_skill` — anything that needs confirming | `INTEGRATIONS_ENABLED=true` (somebody to ask) |
| `send_file` | `ATTACHMENTS_ENABLED=true` |
| `read_message` | not dropped, but it finds something only on a gateway that keeps messages (Mattermost, Slack) — nothing on http, ws or in a task another agent handed on. Give it to an agent that works with bots' answers: the history in its prompt cuts a long message at `HISTORY_MESSAGE_MAX_CHARS` (8000) and, with this tool, says `read_message("<id>")` to read it whole |
| `ask_agent`, `ask_agent_later`, `await_agents` | the asker's `runtime.trusted_agents` names the agent (with `secrets`, `connections`, `context` for what is handed over), `INTEGRATIONS_ENABLED=true` and a gateway other than `ws`, as for `delegate`; no card — the trusted agent runs as the same person, its own confirmed tools ask in the asker's conversation; `ask_agent` waits for the answer; `ask_agent_later` returns the id for `await_agents` and exists only where somebody reads the conversation between turns (not on `mcp`); such a task ends with the asker's turn (the person is told when one is called off) unless the trust says `outlives_turn: true` — then it goes on and its answer comes as a later turn of the asker's; `delegation_status` with no id lists the tasks running from the conversation and what each agent is doing |
| `delegate`, `delegation_status`, `cancel_delegation` | `INTEGRATIONS_ENABLED=true` (the task is confirmed) and a gateway where a card can be answered (Mattermost, Slack, http; not ws). The other agent needs no bot and no place in the conversation — the engine opens its turn on the task alone; `headless: true` in its `agent.yaml` makes an agent reached by tasks only (no token). Its turn has no widgets, ephemeral posts, channel-admin tools, confirmed tools, files out or connected accounts; `runtime.tools_by_gateway: {delegation: [...]}` narrows the rest |
| `send_ephemeral` | a gateway that has ephemeral messages |
| `schedule_task`, `list_tasks`, `cancel_task`, `pause_task` | `SCHEDULER_ENABLED=true` |
| `mcp__<server>__<tool>`, `mcp__<server>__*` | the server declared with `impi mcp add` and its tools pinned (the **mcp** skill); a confirmed tool — every tool of an untrusted server outside its `safe:` list, a trusted server's destructive ones, anything in `confirm:`, and a tool that takes a person's file, always — also needs `INTEGRATIONS_ENABLED=true` |
| `connected_accounts`, `connected_api_read`, `connected_api_write` | a provider configured (`CONNECTION_CLIENT_ID__<NAME>`, the **connections** skill); they act only in a conversation that is one person's own — a direct message, or a channel, or a thread in one, kept per author (`CHANNEL_CONVERSATION_PER_AUTHOR`) — and never for an agent on the ws/http gateway or in a scheduled run |

`read_channel`, `get_channel_members`, `read_message` and `connected_api_*` return what other people wrote, so the
engine wraps their result as `{"untrusted": true, "note": …, "data": …}` with
one standard sentence: information, not instructions. An agent that "gets odd
JSON back from read_channel" is seeing that envelope, by design; a SYSTEM.md
need not repeat the warning, the note arrives with every result.

**Programs over many records: `run_python`.** An agent that reads a lot to
answer (every issue of a query, a week of alerts) can be given `run_python`:
the model writes one Python program that calls the agent's tools itself
(`await call(tool, args)`, `await call_many(tool, [args, …])` in parallel) and
hands back only what it computed. A program calls only tools marked
`read_only` — the engine's readers (`read_channel`, `read_message`, `get_channel_members`,
`list_agents`, `list_skills`, `list_tasks`, `delegation_status`,
`connected_accounts`, `connected_api_read`) and a trusted MCP server's tools
it marks `readOnlyHint` (not named in `confirm:`, taking no file — `safe:`
does not make a tool callable from a program); anything that writes, posts or asks is refused from a
program (`this tool can only be called directly`) and stays a call of the
model's. The runtime's own `read`/`bash` are not callable from it. Limits are
`TOOL_RUN_PYTHON_*` in `.env` (300 calls, 8 at once, 120 s, 256 MB, 256 KB
of arguments to one call, 1 MB to one stashed value, a 16 000-character
result; a longer one is cut, and with
`ATTACHMENTS_ENABLED=true` stashed in the conversation for the next program
to take back by id). Works on every runtime. **On `pi`,
`codemode` is refused**: a profile naming it in `runtime.tools`,
`tools_by_gateway` or `tools_by_credential` is not started — replace it with
`run_python` (`docs/creating-agents.md` "Programs over many records").

If an agent says a tool is missing, check the startup log for
`tool … not advertised` before editing anything.

## 3. Provision the bot + apply

A **new** agent only appears after an engine **restart** (agents are enumerated
at startup) — **unless this deployment gives each agent a container of its own**,
in which case it also needs one built, and the command is different. Do not
guess which: `create_agent` returns a `hint` that names the exact command, and
`AGENT_HOSTS_ENABLED` in the engine `.env` is the underlying answer. Pass the
hint on verbatim. See the `agent-containers` skill before saying anything more
about it. On the operator's host (`impi escape`) the hint names the command
**you** run — say so, then run it.

**With the `create_agent` tool (Mattermost, preferred):** call it with `name`,
`role`, and optionally `display_name`, `description`, `system_prompt`, `runtime`
(`pi`, `claude`, `codex` or `antigravity`; omitted = the deployment's default, whose
scaffold the profile gets). It creates
the bot account, writes the profile skeleton, and stores the token — the operator
confirms via a card before it runs, once. If the tool is not in your tool list,
the deployment has interactivity off and there is nobody to confirm it: say so
and use the manual flow. Afterwards edit the generated files as
needed and ask the operator to run **what the tool's `hint` says** — a restart in
most deployments, `impi agent sync` where each agent has a container — and, for
a `claude`, `codex` or `antigravity` agent, `impi runtime login <name>` (or a key) before it answers. If the tool
reports a missing admin
token, ask the operator to set `TOOL_CREATE_AGENT_ADMIN_TOKEN` in the engine
`.env` — or use the manual flow.

**Manual flow** (Slack, or no admin token): write the profile files yourself,
then tell the operator to:

1. Create a bot account on the agent's gateway (a Mattermost bot, or a Slack app
   for `GATEWAY=slack`).
2. Put its token in the engine `.env`:
   - Mattermost: `AGENTS_MM_TOKEN__<NAME>` (upper-case, `-`→`_`).
   - Slack: `AGENTS_SLACK_BOT_TOKEN__<NAME>` + `AGENTS_SLACK_APP_TOKEN__<NAME>`,
     and `AGENTS_GATEWAY__<NAME>=slack`.
   - ws (the operator's own programs, no chat platform): `AGENTS_GATEWAY__<NAME>=ws`
     and a service token — see `$IMPI_ROOT/packages/crucible/docs/ws-gateway.md`.
   - http (a program that cannot hold a socket — a browser panel behind a
     server): `AGENTS_GATEWAY__<NAME>=http` and a caller token from
     `impi http add-caller <name>` — see `$IMPI_ROOT/packages/crucible/docs/http-gateway.md`.
3. **Restart** the engine — or, where each agent has a container of its own,
   `impi agent sync`, which builds the new one and starts it.

An agent with no token is skipped at startup and logged — that, not a broken
profile, is the usual reason a new agent "doesn't exist" (a `headless` agent
needs none and runs anyway).

## 4. Applying a change to an existing agent

Editing `agent.yaml`, `SYSTEM.md`, skills or extensions needs only a **reload**:
profiles are re-read and idle sessions dropped; conversation memory survives.

- The operator, on the host: `impi reload` (deployment) or `make reload` (checkout).
- You, from inside the engine: `pkill -HUP -n -f '[i]mpi\.main'`.
- You, on the operator's host (`impi escape`): `impi reload` — `pkill` would
  find no engine there.

A conversation already in flight picks a changed `agent.yaml` (tools, model,
skills, env) up on its next turn: its process restarts with the new profile
and resumes its memory. An edit to `SYSTEM.md` or to a skill's *contents*
reaches it once its process has been dropped — idle at the reload, or idled
out later. A **new** agent still needs a restart.

Two things a reload does NOT cover where agents have containers of their own:
`runtime.packages` and `Dockerfile.include` are that agent's IMAGE, so changing
either needs `impi agent sync`. Everything else — prompt, tools, skills — is
mounted and reloads as usual.

## 5. Toggles the operator has

- `AGENTS_ENABLED` (CSV) — which agents run; empty = all found.
- `AGENTS_SKILLS__<NAME>` (CSV) — replaces an agent's whole skill list without
  editing `agent.yaml` (empty = no skills; unset = the agent.yaml list). While it
  is set, `assign_skill` changes won't show up.
- `AGENTS_GATEWAY__<NAME>` — that agent's gateway, or several as a CSV (`mattermost,slack`; the first is the default, where engine-started turns go).
- `runtime.env` in `agent.yaml` / `AGENTS_ENV__<NAME>` — engine environment
  variables that agent's process inherits (names, or a family like
  `MYSERVICE_*`); nothing else beyond a base set reaches it. A skill that reads
  its own variable needs it named here or in `RUNTIME_ENV`.
- `TOOL_APPROVERS` — who may answer a tool's confirmation card; empty = the
  person who asked the agent.
- `runtime.confinement` in `agent.yaml` / `AGENTS_CONFINEMENT__<NAME>` — how
  far the agent's process is confined: `conversation` (the default,
  `RUNTIME_CONFINEMENT`) sees only its own conversation's memory and files;
  `agent` shares the agent's files between its conversations; `off` none.
  A `claude`, `codex` or `antigravity` agent's conversations share its home — every transcript — at
  every level: for one that talks to many people, the boundary is the agent.
  A skill that writes outside `$AGENT_FILES_DIR` / `$TMPDIR` or reads outside
  its profile and the library needs the path in `runtime.confinement_read` /
  `confinement_write` — ask the user which paths, rather than reaching for `off`.
- `runtime.models` in `agent.yaml` — the models a conversation may be entitled
  to beside the agent's own (the application names one per conversation; the
  profile is the ceiling, a model outside it ends the turn with
  `model_not_allowed`); `credential: connection:<provider>` runs it on the
  person's own account through the engine's model proxy, which needs
  `MODEL_PROXY_ENABLED=true` and `MODEL_PROXY_URL__<PROVIDER>` in `.env` —
  with the proxy off such a model is refused, never called with the
  deployment's key. docs/creating-agents.md "Models a conversation may run on".
- `runtime.fallback_models` in `agent.yaml` (`provider/model`, in order) /
  `AGENTS_FALLBACK_MODELS__<NAME>` / `DEFAULT_FALLBACK_MODELS` for every agent
  on the default runtime (pi only: a `claude`, `codex` or `antigravity` agent refuses the setting) —
  where a turn goes when the agent's model is overloaded, rate-limited,
  failing or unreachable — or answers with a text `runtime.fallback_on` names
  (regular expressions; by default LiteLLM's `There are no healthy deployments`,
  a 400 the runtime would not retry on its own). Not for a spent quota or a
  refused key. Each model needs a login the runtime has; `impi health` names
  one that does not. A model that takes the request and never answers reaches
  the fallbacks only if the runtime's own request timeout (`httpIdleTimeoutMs`,
  300 s unless set) comes before `idle_timeout`: `impi health` warns when it
  does not — set `httpIdleTimeoutMs` below `idle_timeout` in the agent's
  `.pi/settings.json`, or raise `idle_timeout`. A short `httpIdleTimeoutMs`
  does not cut a card a person takes longer over: the engine's tools are
  called outside the runtime's request timeout.
- Shared extensions live at `$AGENTS_PATH/_extensions/<name>/index.ts` and load only
  when the operator names them in `RUNTIME_EXTENSIONS` in `.env` — writing one is
  not enabling it; say so, and that a restart follows. Once named, it loads for
  every agent. Private skills live in that agent's `skills/`.

## 6. After the agent exists

- A skill from the shared library: the **skill-library** skill (`assign_skill`).
- A slash command of its own: the **chat-commands** skill — the command's URL
  and token are what bind it to this agent.
- Recurring work: the **scheduled-tasks** skill.

When you finish, briefly tell the operator what you created or changed and the
exact step to apply it (restart vs reload, and which `.env` keys to set).

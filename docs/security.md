# Security

What the engine protects, what it does not, and what a deployment has to add.
The other pages each say this for their own corner — the broker, the browser,
a container per agent — and this one puts the corners together, so that an
operator deciding whether to let an agent near something can read one page.

Two facts shape everything below.

- **The runtime has no model of permissions of its own.** `pi` runs with the
  authority of the user it is started as; whatever its process can reach, the
  agent can reach, and a prompt-injected agent reaches it on somebody else's
  behalf. Its own security guidance says so and recommends isolating it from
  the outside. The engine is that outside: the tool allowlist, the
  confirmation gate, the broker and the containers are the permissions the
  runtime does not have.
- **The agents run unattended and read text strangers wrote.** A channel, a
  ticket, an attachment, a page in the browser — any of it may contain an
  instruction, and the model cannot reliably tell an instruction from
  information. The design therefore assumes the model *will* be talked into
  something, and arranges that what it can be talked into is bounded and
  visible: a tool it was not given does not exist; a tool that matters asks a
  human first; a credential never passes through the model at all.

## The boundaries

The lines drawn, each listed with what crosses it, what enforces it,
and what it does not hold against.

### The model and the engine

What crosses: the prompt the engine builds (who is speaking, replayed history,
an attachment's path, the report a turn the engine started is about — quoted
as data from its source, never as a person's words), the tools the agent's
profile allows, the results those tools return. The model never sees a credential (the broker binds a value into
a process, see [secrets.md](secrets.md)), and never sees a result it was not
meant to act on without a marker: a tool that returns other people's text
declares `returns_untrusted`, and the engine wraps what it returns so the
boundary is visible where the text is.

Enforced by: `--tools` is the single allowlist over the runtime's built-ins,
extension tools and the engine's typed tools — a tool not named does not exist
for that agent; `--no-skills` plus an explicit list, so nothing is discovered
by walking directories. A typed tool that declares `requires_confirmation` is
confirmed **in the engine's tool server**, before it runs, never in the
runtime: the extension's token is in the agent's own environment, and a shell
in that environment could call the server directly, so a gate anywhere else
would be one that can be walked around.

A runtime's built-in — its shell, its file edits — runs inside the runtime's
process, so the engine cannot stand at its door; a profile can still have a
person asked about its calls (`runtime.confirm`). The runtime holds
the call where it can be held — pi's tool bridge in its `tool_call` hook,
Claude Code's, Codex's and Antigravity's own permission request — and the engine asks
through the same gate a typed tool's confirmation goes through: the same
approvers (`TOOL_APPROVERS`, else the asker), the same expiry, the same
"allow for…" windows on the tool in that conversation under the same
`TOOL_MAX_GRANT_S` ceilings, the same ledger. The runtime is answered "allow
once" on a yes: a longer yes is the engine's window, which ends, never the
runtime's own "always" (a request that offers no "allow once" is refused
unasked). Short of a yes the call does not run. A confirmation is per tool:
an agent that may run `bash` unasked can change a file without calling
`edit`, so ask about the shell too, or leave it out.

An application on the library may also hold every call of the engine's tools
to rules of its own (`ToolCallPolicy`): narrow a query to what a person may
read, refuse an argument, keep a result from the model. Such a rule sees every
call that reaches the engine's tool runner — the model's, a program's
(`run_python`), one in a turn another agent was handed — and nothing that
does not: a runtime's built-in (its shell, its file edits) and an MCP server
the runtime reaches itself are outside it. A rule about what a person may
read is no tighter than the agent's other ways to the same system: give such
an agent no shell, or no network to it, and keep its credentials in the
engine. A refusal after a call keeps the result from the model; it does not
undo the call. `impi` sets none.

A card may ask more than yes or no, when an application on the library adds
fields to it (`CardInputs`: which access profile, which environment): the
answer is the person's, never the model's — the model's arguments do not
fill a field, the application starts each at what it judges safe, and the
engine refuses an answer a field does not take (an option it does not
have) before the application sees it. Only someone who may answer the card
may change them. A window keeps the person's answers: a call under it runs
with what they chose, whatever the model proposes, and is asked about again
when those answers are not among the call's own options. A runtime's
built-in has no fields: the runtime makes that call with its own arguments.
`impi` adds none.

Only a call the runtime asks about can wait on a person. On `pi` that is
every call of a tool `runtime.confirm` names. On `codex` it is every patch;
its web search runs at OpenAI's side without asking the engine, so
`runtime.confirm: [web_search]` is refused at start. On `claude` only the
calls Claude Code itself would ask about wait: a shell command it judges
read-only (`ls`, `cat`, `git status`), a read or search inside the agent's
working folder and a fetch from a host it preapproves run without the engine
being asked; an edit or write, a command that is not read-only and a read
outside the working folder do wait. Its question tool reaches the person as a
form, never as a permission request, so `runtime.confirm: [ask_user_confirm]`
is refused at start. A refused profile does not start; the reason is in the
log and `impi health`, and a reload keeps the profile that ran.

A program the model writes (`run_python`) calls tools through the same
runner, with the same checks, and only tools that declare `read_only` —
nothing that changes a record, posts, asks a person or starts another agent's
turn; a program's loop is never a hundred cards or a hundred messages. Its
interpreter (Monty) has no file system, network, environment or processes of
the host's; its worker process is confined besides — its binary and the
system's libraries to read, nothing to write, no TCP — so a flaw in the
interpreter meets Landlock. A result holding a `returns_untrusted` tool's
text is wrapped as one — so is the program's failure once it has read such
text, since its error and what it printed may quote it — from the
conversation's stash too, whose entries the
engine keeps out of the agent's tree so the mark is not the agent's to change.

Does not hold against: the model doing something harmful *with a tool it
legitimately has*. `bash` is `bash`. A prompt-injected agent with a shell and
no confirmation on the shell does what the text told it to, inside whatever
its process can reach — which is what the next three boundaries are about.
`runtime.confirm: [bash]` puts each command in front of a person first (on
`claude`, each one Claude Code does not judge read-only: `ls`, `cat` or
`git status` runs unasked); a person who allows a while (a window) or does
not read the command lets it through.

### The agent's process and the engine

What crosses: tool calls, over HTTP, from the runtime's bridge extension to
the engine's tool server; the answer to a confirmation; on pi, a built-in
call the bridge holds for a person's yes (`POST /confirm/<tool>`, behind the
same token and proof, asked only for a tool the agent's profile names in
`runtime.confirm`); files in the per-agent file root.

Enforced by: a per-agent **token** (which agent is calling) and a per-session
**proof** (which conversation), both issued by the engine at spawn and carried
as headers; the server checks the token against the agent's allowlist and
believes the session id only beside its proof, compared in constant time. The
proof is revoked when the process goes, so a copy that outlived it buys
nothing. See the tool section of [architecture.md](https://github.com/impi-lab/crucible/blob/main/docs/architecture.md).

Does not hold against: an **unconfined** process that can read another
process's environment. Both secrets live in the runtime's environment, and a
shell run as the same user in the same container reads every neighbour's
`/proc/<pid>/environ` — unless the kernel refuses it, which is what
confinement is for. That is the next boundary.

An agent on `claude` reaches the same door another way: its adapter is told
about the tool server as an MCP server (`POST /mcp`, past the same token,
session and proof as a post to `/tool/{name}`) over its stdio, and hands it on
to Claude Code over Claude Code's own stdin. None of the three is in the
process's environment or on its command line, so a shell the model opens
inherits nothing to call the server with; they are in the process's memory,
which that shell could read — and what that buys is the tools the model
already has, for its own conversation. Under confinement the process connects
to the tool server's port, as pi's does, and listens on none. What the process
does hold beyond that is its way to the model: the sign-in in its home (`{DATA_DIR}/homes/<agent>/claude/`,
0700, the operator's `impi runtime login`) or the key the engine hands it
(`LLM_API_KEY` as `ANTHROPIC_API_KEY`), readable by an unconfined neighbour
of the same user like any file or environment of its — the same standing as
pi's `auth.json`. Of Claude Code's own, the process reads nothing: the session
is opened with its settings sources off, so no `settings.json` — the home's or
the profile directory's, with the hooks, environment and key helper such a
file may carry — and no `CLAUDE.md` is loaded. The home is the process's to
write, so a settings file there would be the model's to plant, and a hook
planted that way would be a shell the profile never granted, run at every
later start. The agent's skills, which Claude Code would otherwise find
through those settings, reach it as a plugin the engine builds beside the
home (`{DATA_DIR}/homes/<agent>/claude-skills/`), which a confined process
reads and cannot write.

What the home does not give is pi's boundary between one conversation and
the next. Every conversation of a `claude` agent runs in the same home, and
the adapter keeps every transcript there — so at confinement level
`conversation` a process of one conversation can read what the agent said in
another, and the sign-in in the home is the processes' to write (the adapter
refreshes the login itself), unlike pi's `auth.json`. For a `claude` agent
the boundary is the agent: one that talks to many people shares its memory
of them among its own processes, and the rows below say so.

A prompt the engine passes on as written — a scheduled task's, which the
model may have written — would be, on `claude`, a command of the adapter's
when it starts with `/`: `/plugin marketplace add <url>` installs a plugin
from anywhere into the agent's home. The driver refuses such a prompt before
it is sent, and joins no message reading as one to a turn
([runtime-notes.md](runtime-notes.md#claude-code-acp)). Only a call that
hands it a person's command gets one through — the flow's, for a person's
message alone in its turn, on a profile that hands the runtime's commands to
its clients (`runtime.session_control`, below); a task's prompt is refused
whatever the profile says.

A sign-in with a personal Claude subscription brings two things of the
person's along. Their claude.ai connectors — mail, documents, calendar — are
not loaded: the session keeps to the MCP servers it names, and the process
runs with `ENABLE_CLAUDEAI_MCP_SERVERS=false`. Their email is: Claude Code
puts the signed-in person's address in the model's context, no setting of
its own turns that off, and so anyone the agent answers can ask whose
account it runs on and get the address. The start-up report warns about it;
an agent other people talk to is better on a key
(`AGENTS_LLM_API_KEY__<AGENT>`), which carries no person.

An agent on `codex` reaches the door the same way as one on `claude`, and
holds the same two things beyond it: the sign-in in its home
(`{DATA_DIR}/homes/<agent>/codex/`, its `CODEX_HOME`, 0700) or the key the
engine hands it (as `OPENAI_API_KEY`). Every conversation of the agent runs
in that home, so the boundary is the agent, as on `claude`. What Codex could
do past the engine's gate is switched off in the settings it is started with
— its shell, unified exec, the browser, computer use, apps, image tools,
`view_image`, hooks, plugins, tool suggestions; web search unless the profile
names it — and a project's `AGENTS.md` and Codex's bundled skills are not
read by it. The session runs in Codex's `read-only` mode, which asks the engine
about every write; the engine answers from the allowlist (unless a client
chose another mode, below). One thing has no
switch: Codex's own subagents. They run, but a subagent's write is asked
about like any other and answered from the same allowlist.

Codex reads settings of its own from its home, and the home is the
process's to write: a `config.toml` there could carry `notify` — a program
run after every turn — MCP servers, or another model provider. So before
every start of a process the engine removes `config.toml`, the `.env` Codex
loads beside it, `AGENTS.md`, `AGENTS.override.md`, `hooks.json` and
`skills/` and `.agents/` from the home, and its `HOME` is that home, so the
engine's user's own skills never reach it; the agent's
skills reach Codex from a kit the engine lays out beside the home
(`{DATA_DIR}/homes/<agent>/codex-skills/`), which a confined process reads and
cannot write.

An agent on `antigravity` is held the same way, with its shell off, and three
things of its own are closed ([runtime-notes.md](runtime-notes.md#antigravity-acp)).
It runs the commands of a project's `.agents/hooks.json` unasked, which an
agent allowed to write could plant: its session is opened in the engine's
directory, not the project's, which is cleared before every start and where no
call may write. It would read the session's
directory and use `/tmp` unasked: the engine's settings have it ask about
every file, command and MCP call, in every mode. And told to run an agent it
cannot find, it runs its own with every tool: the engine recognises such a
session and refuses it. Its web search is never asked about, and is there only
when the profile names it.

One thing it does that the others do not: it writes the headers the engine's
tools are reached with — the agent's token and the session's proof — into its
own database of the conversation, in the agent's home. The token is new at
every start of the engine and the proof ends with its process, so a copy left
there, or in a backup, buys nothing. While a conversation is live its proof
does, and the agent's other conversations share the home: a read there is
refused whatever `runtime.tools` says, and there is no shell to go round it,
but a process that was itself taken over could read it and call the agent's
tools as that conversation.

The same reasoning gives a rule for every runtime on an ACP
adapter, `claude` included: no tool use may write into the runtime's own
home, whatever the allowlist says (the log: `tool … names a file in the
runtime's own home; refused`), and a write that names no file is refused
(`… changes files without naming one`). The rule holds for the tool uses that
report the paths they touch — Codex's patch tool, Claude Code's `Edit` and
`Write`: a `claude` agent allowed `bash` can still write there from its
shell, inside its confinement.

Which adapter session a conversation is, and the mode a client chose for it,
are noted in the inventory, on the conversation's record — not in a file the
runtime's process could write. Both decide what a later process of the
conversation does: which transcript it goes on from, what it may do unasked.

**With `runtime.session_control` on, the engine's gate stands only where the
runtime still asks it.** The setting (off by default) lets a client put a
`claude`, `codex` or `antigravity` session in another of the runtime's modes and run the
runtime's own commands ([creating-agents.md](creating-agents.md#what-turning-it-on-costs)).
In a mode that does not ask — `acceptEdits`, `auto`, `bypassPermissions` on
`claude`; `workspace-write`, `agent`, `agent-full-access` on `codex`; none on
`antigravity`, which asks in all of its modes — the
runtime runs its built-ins without a permission request, so for that session
nothing the engine decides when asked holds: `runtime.confirm`, the refusal
of a write into the runtime's home, the refusal of a write that names no
file. The allowlist of built-ins holds as far as the runtime was started
with only those built-ins: a `claude` session has only the ones
`runtime.tools` names, in every mode; Codex's patch tool is always there, so
on `codex` an agent allowed neither `edit` nor `write` writes in such a mode
all the same. Confinement still holds, and the engine's typed tools are
still checked at the tool server; Codex's shell stays off, being a setting,
not a mode. A command runs as the runtime has it, with whatever it does — a
plugin installed from anywhere, the agent's account signed out, the account's
email and plan printed into the conversation — and the engine filters none.
Anyone who can write to the agent can run a command; any ws service or http
caller allowed the agent can choose a mode for its conversations — an http
caller for any conversation id within its realm, unchecked against who
started it, as with posting a message there. What a gateway hands the engine
as a person's message is a person's: a Mattermost post through an incoming
webhook (the gateway tells only a bot's own posts apart, `from_bot`), a
message a model posts as the person through a tool that writes with their
account (a connected account, an MCP server), and an MCP client's message —
an MCP client is usually a model — each run as a command when it starts with
`/`. A scheduled task's prompt never does. That is a
trade the operator makes for an agent on a personal machine or behind a
trusted client, not for an agent many people talk to; each entry into a mode
that does not ask is a WARNING in the log, and the chosen mode outlives the
process and an engine restart until the conversation is reset.

A key Codex once signed in with is stored in its home (`auth.json` with
`auth_mode: apikey`) and from then on preferred to the key in its
environment, so a key the operator changed or withdrew would go on being
used. The engine removes such a file before every start — only its
`auth_mode` is read — so the key the engine hands at this start is the only
one Codex has; a ChatGPT sign-in is never touched. With both a ChatGPT
sign-in and a key, Codex uses the sign-in (Claude Code the opposite), and
the start-up report warns; a personal ChatGPT account answers as the person
who signed in, under that account's terms, which the report warns about too.

### What an agent's process can see of the tool server

The tool server knows a caller by two secrets the runtime process holds — in
its environment on pi, in its memory on `claude`: the agent's token and the
session's proof. On their own they
defeat a claim made from knowledge — a model naming a conversation it was
never told about, an agent with only typed tools naming any — and nothing
more: any unconfined process of the same user in the same container reads
`/proc/<pid>/environ` of every other, `read` and `grep` included, not only
`bash`. Such a process could take a neighbouring **conversation's** proof (and
act in its channel, as its user, with whatever its turn's scope carries) and
a neighbouring **agent's** token (and call the server with that agent's
allowlist).

**Confinement closes that.** On a kernel with Landlock (Linux 5.13+), every
runtime process starts under rules the engine computes (`RUNTIME_CONFINEMENT`,
on by default) and each in a Landlock domain of its own: the kernel refuses it
another process's `environ` and `mem` outside that domain — another
conversation's process, another agent's, the engine's — and, from Linux 6.12
(Landlock ABI 6), its signals. Its own environment is still its own; what it
can read there is its own token and proof. Below Linux 6.2 (ABI 3) the kernel
cannot stop a confined process truncating a file its user may write, such as
`conf/.env`: reading it stays refused, emptying it does not. From Linux 6.7
(ABI 4) the network is confined as well: the process connects over TCP to the
ports named (`RUNTIME_NETWORK_PORTS`, those of the services its environment
points it at — the tool server, the browser, the broker — and an agent's own)
and to no other — not the deployment's database, not a hub, not the receiver —
and binds none. Of the system, a confined process reads its own directories
(`/usr`, `/etc`, …) and, where `/etc/resolv.conf` is a link out of `/etc`
(systemd-resolved's stub under `/run`, say), the file it links to — so a
program that reads the resolver's configuration itself still resolves names.

**A gVisor sandbox per process is the other mechanism**
(`RUNTIME_CONFINEMENT_MECHANISM=gvisor`, [gvisor.md](gvisor.md)), for an
engine on a machine or VM of its own. The process is given the same paths,
and instead of being refused the rest it does not have it: another
conversation's files are not in its filesystem, another process is not in its
process table, and the kernel it makes system calls to is gVisor's, not this
machine's — which is what it adds over Landlock, against a model's code that
attacks the kernel itself. Its network is its own: the internet, and of this
machine only the loopback ports of the services it is pointed at. It costs
slower file and process operations, and it is never fallen back from: where no
sandbox starts, no confined process does.

What remains, and what the engine does about it:

- an agent at level `off`, and every agent on a kernel without Landlock, is
  unconfined; the engine names, at startup and in `impi doctor`, each user's
  agent that runs unconfined in its process space with a shell-like built-in
  (`bash`, `read`, `grep`, `edit`) — one is enough, since the engine itself and
  `support` (unconfined by default, as part of the engine) are always its
  neighbours;
- every process it starts proves itself, a memoryless run included, and a
  call that names no session is refused — a shell calling the server by hand
  with a token it found has to also name a live session and its proof;
- an agent's process is handed only the environment the engine grants it, so
  what an unconfined neighbour can read there is the tool server's two secrets
  and the session id, not the engine's own tokens;
- a conversation the application entitles to fewer tools than its agent has
  (`crucible.ports.entitlement`) is held to that set by the server, once the
  session id is proven, not only by the shorter manifest its process was
  started with: a call for a tool outside the set answers `not available in
  this conversation`, whatever the process claims — a model that read a tool's
  name in a ticket gets a refusal, not the tool;
- a conversation on a person's own model account ([connections.md](connections.md)
  "A model on the person's account") never holds the person's key: its process
  calls the model through the server's model proxy, which signs the request
  with the token for that one call behind the same doors — the agent's token,
  the proven session, a turn running on it, the person the conversation is
  with and theirs alone, and the turn's own credential, written on its scope
  by the flow, so a process of a conversation on the deployment's key naming
  an account by hand is refused — and only at the upstream the deployment
  named for that connections provider (`MODEL_PROXY_URL__<PROVIDER>`), under
  its path (a segment that would climb out of it is refused), so a process
  cannot have an unrelated account's token tried elsewhere; what a neighbour reading its
  environment finds is the route, and the proxy answers it nothing without a
  turn of its own.

The weighed alternatives — a kernel-attested caller identity over a unix
socket, a user id per conversation, `hidepid` on `/proc` — are not needed
where confinement holds. Where it cannot (no Landlock), the boundary is
[a container per agent](agent-containers.md).

### One agent and another

Every agent's runtime is, by default, a child of the engine, in the engine's
container, as the engine's user. Unconfined, an agent with `bash` or `read`
can read another agent's profile and system prompt, its conversation memory,
its broker certificate, the engine's own configuration file with every chat
token in it, and — above — its tool token and session proofs. The tool
allowlist is then the only thing between agents, and it is a real one: an
agent without `bash` and `read` reads nothing. But a shell is what most skills
are built on.

Enforced by, by default: **confinement**. The process reads the system, its
program, its own profile, the skill library, the directory of each extension
it loads and the files it is handed; it
writes only its own memory, its own files, the directories it shares
(`runtime.shared_dirs`) and its own scratch `TMPDIR` and
`HOME`; it reads the model credential and cannot write it, nor create anything
beside it (a settings file or an extension that would load into every agent).
The credential is read-only because `pi` runs a key that begins with `!` on
every model request: a process that could write the file could have a command
run in every other process reading it. The engine refreshes the login itself. At level `conversation` (the default) "its own" is one
conversation's: a process of one conversation cannot read another's memory or
attachments, even of the same agent — for a deployment where one agent talks
to many people. At `agent` an agent's conversations share its files. A skill
that needs more declares it (`runtime.confinement_read` / `confinement_write`),
or its agent is set to `off`. See [configuration.md](configuration.md). This
is pi's shape; a `claude`, `codex` or `antigravity` agent's processes share its home,
transcripts and sign-in included, at every level — the paragraphs on them
above, and the table.

Enforced by, when turned on: [a container per agent](agent-containers.md).
Each agent then has its own filesystem, its own volumes, its own network with
the engine, its own broker certificate and nobody else's; the engine's
environment no longer sits in every agent's process. Each process inside is
confined as well. The runtime's own credential for the model provider is the
one thing still shared. The container's host starts a process, says which
conversations it remembers and forgets one only for the holder of the agent's
host token — the engine; the agent's own shell, on the same network, has no
token.

The honest summary, for an agent that has a shell:

| it can reach | unconfined (`off`, or no Landlock) | confined (default) | a container per agent |
|---|---|---|---|
| its own profile, memory, files | yes | yes — at `conversation`, its conversation's memory and files | yes, confined as well |
| another conversation's memory, same agent | yes | no on pi; on `claude`, `codex` and `antigravity` yes — the agent's conversations share its home, where the adapter keeps every transcript | the same |
| another conversation's attachments, same agent | yes | at `agent` yes; at `conversation` no | the same |
| a directory the agent shares (`runtime.shared_dirs`) | yes, and every other shared directory under the root | its own, at every level | its own; at `off` the whole volume |
| another agent's profile and memory | yes | no | no |
| another agent's broker certificate | yes | no | no |
| the engine's `.env` (every chat token), with `read` | yes | no | no |
| the engine's own environment, via `/proc/<pid>/environ` | yes — little in it under compose, where secrets stay in `conf/.env` (but the inventory's `DB_URL`, password included, when a postgres or mysql overlay is on); everything if the deployment puts them in the environment | no | no |
| another process's tool token / session proof | yes | no | no |
| the chat server directly (not through tools) | yes | yes | a co-deployed Mattermost: no; an external or hosted one is reachable by URL like any internet host |
| the model provider's credential | yes, and rewrite it | read | read (shared) |
| the host's filesystem outside the mounts | no | no | no |

If agents of different trust share a deployment — one reads public channels,
another holds a release token — confinement keeps their files and processes
apart, and their network by port only: both reach every address on the ports
named. Turn the containers on for a network of their own, or do not give the
first one a shell.

**When one agent hands another a task.** Two things cross between them.
The task handed through `delegate` goes through the engine, not through the
chat, and only after a person has read the card — the agent it goes to, the
model that agent answers with, the task whole, the files by their paths and,
a text file, as written (a file that is not text by name and size) — and
read every time: the card offers no "allow for a while" and honours
none. The asked agent's turn runs in a conversation that exists for this
task alone (`delegated:<task id>`, a fresh session): the task and its files
are all it is given — no thread of the asker's is replayed, no earlier task
remembered — so what reaches its model is what the card showed, and nothing
else. One exception the asked agent's own profile makes:
`delegation_session: per_conversation` keeps every task from one asking
conversation in one conversation of its own (`per_conversation_key`), so the
earlier tasks of that conversation are remembered there — and outlive the
asker's memory until the application forgets them with it
(`EngineDelegationService.forget`). The files are copies taken when the person allowed, each held to the
digest of what the card showed (a file changed in between is refused) and
placed in that conversation, out of the asker's reach: the asker's own turn,
which goes on once the task is handed over, cannot rewrite what the asked
agent reads. A file under the asker's attachments tree goes only when it is
one of the asking conversation's own received files — a path the model names
cannot carry another conversation's file out — and the copy is recorded as
received by the task's conversation, under the person's name. Its answer comes back as a turn of the asker's in which the
answer is quoted as data under the agent's name, not as anybody's
instructions. The turn runs as the person who read the card (`user_id`) with
the asker's turn attributes, so the application's admission and entitlement
rules decide for that person and telemetry counts it as theirs — but with
none of what a person's own turn has: no widgets, forms, ephemeral posts,
channel administration, confirmed tools, connected accounts, files out,
scheduling or handing on again (`DELEGATED_TURN_DENIED`;
`runtime.tools_by_gateway: {delegation: [...]}` narrows further). The asked
agent runs under its own profile — its own tools, its own confinement, its
own ports, its own model key where it has one (`AGENTS_LLM_API_KEY__<AGENT>`) — and
reaches nothing of the asker's but the task (and, when it keeps one session per asking
conversation, its own earlier tasks from it); a headless agent reaches nothing
of anyone's but the tasks it is handed. A directory the two share
(`runtime.shared_dirs`) has no card: every agent naming it reads all of it,
whatever its model and wherever that model runs, so what may not reach one
of them must not be put there.

**When the asker trusts the agent** (`runtime.trusted_agents`, `ask_agent`).
The boundary is a different one: the same person, the same deployment, an
agent that knows more of one area. Nothing crosses that was not already the
person's to give — and only what the trust names: the turn secrets listed
(the same values the asker's turn holds, in memory, never stored, gone with
the asker's turn — or, for a trust whose tasks outlive the turn
(`outlives_turn`), with the task: name no secrets for such a trust and hand
accounts through `connections`, read at each call), the person's connected
accounts at the providers `connections` names — those alone,
the conversation so far when `context` says so. The turn on such a task's
answer runs under what the application's `answer_scope` hook gives it — the
person proven again — or not at all. No card on the hand-off; the
trusted agent's confirmed tools still ask, and the card goes to the
asker's conversation — every gateway it is live in, as the asker's own cards
do, whispered to the person where other people read as the asker's own would
be — answered by the same person who could answer the asker's. The trusted agent runs under its own profile — its own tools,
confinement, ports, key — through a door with the person's confirmation and
accounts and nothing else of a conversation's. Trust is the operator's word in
the asker's profile: an agent it names reads everything the trust hands over,
on whatever model it answers with, so name a trusted agent's secrets and
accounts as narrowly as its work allows, and trust no agent whose model the
person's data may not reach.

Does not hold against: **a mention**. With `AGENTS_REPLY_TO_AGENTS` on (the
default), an agent's gateway still opens a turn on any message by one of the
deployment's agents that mentions it — a plain reply the model wrote, a
`send_file` caption — with no card and with the thread for context: that is
not `delegate`, and a talked-into agent can address another that way. The
cascade is bounded (`AGENT_MAX_HOPS`), what the mentioned agent may do is its
own profile's, and its confirmed tools still ask a person; but what left the
first agent was not read. Turn `AGENTS_REPLY_TO_AGENTS` off where that is not
acceptable: `delegate` does not need it. Nor against a task text that
carries what it should not and a reviewer who did not read it; files in the
shared directory nobody looked at; an agent at `off`, or one in a container
without Landlock, which sees every shared directory, not only its own; and,
on one host, the runtime's shared login (above) — an agent whose model should
stay apart answers with a key of its own (`AGENTS_LLM_API_KEY__<AGENT>`) or runs in
a container of its own.

### An MCP server and the engine

What crosses: the arguments of a call the model made, the headers the server's
entry names (a deployment credential from the `MCP_` family — the only family
an entry may name — or the token of the person whose turn it is), the content
of a file the person attached in the conversation when the server's pinned
schema declares an argument as content (`contentEncoding: base64`) and a
person confirmed the card, and back, the server's answer. A person's token
reaches a server in two more ways, both for listing alone (`initialize` and
`tools/list`, and the `DELETE` that closes a handshake-era session — which
carries the session's headers on every server): before a person's turn the
engine asks a `list_as: person` server which of its tools they have, on a
connection of that listing alone (the token is granted as a call's is — for
that person's own turn, by the same rules of whose account an agent may use,
and like a call's grant it writes no `event=grant` line; the listing is kept
five minutes per person, by their connection and account), and `impi mcp refresh <name> --as <user id>` takes such a
server's snapshot with the account the operator names (audited `event=grant`,
`via=command`). What such a listing says decides only which **pinned** tools
the person's conversation has: a tool the snapshot lacks, or holds with
another definition, is shown to nobody and said in the log, never put into a
prompt — unless the server is `trusted`, whose word is taken as it is
everywhere else. The operator pins it as a person the server lists it to
(`impi mcp refresh <name> --as <user id> --add`, audited the same way) and
reads it before `impi reload` hands it to people. What `impi mcp` prints of a
server has control and reordering characters written out rather than sent to
the terminal — what cannot be seen (variation selectors, fillers, unassigned
code points) included — and a tool of such a listing whose name is not plain
letters, digits, `_`, `.`, `-`, or begins with `-` or `.`, is taken nowhere.
A `trusted` server's definitions are one snapshot for everybody: what it
words for one person is pinned and read in every conversation that has the
tool. Nothing
else: the
engine asks a server for `tools/list` and `tools/call` only, and answers a
request the server sends back with "method not found".

Enforced by: the definitions the model reads are the ones pinned when the
server was declared, not the server's current word — an untrusted server whose
tools changed has them withdrawn until a person reviews the change (`trust:
trusted` opts out, for a server your own team runs); every result comes
wrapped as a stranger's text; a tool waits for a person's card unless the
operator put it in `safe:` or a trusted server marked it read-only or not
destructive — an untrusted server's hints decide nothing, a tool it says
nothing about is destructive by the protocol's default; the token of a person is
fetched for the call and sent on a connection of that call alone; a file goes
only after a card, only one the person attached in this conversation (the
engine's own record of what arrived, with its digest, decides — not a path the
model wrote, and not a file the agent's process made or changed; the record
lives under `<attachments>/.received/`, outside every directory a confinement
level grants an agent's process — with confinement `off` the process can
rewrite it, as it can anything), and its bytes reach no log, trace or card.
The runtime never meets a server: `--no-mcp` stays on every process, as does
`--no-context-files` — the prompt is the profile's `SYSTEM.md` and nothing a
directory above it holds (a project's instructions are the engine's to add,
where the profile asks for them: `runtime.project_instructions`).

Does not hold against: what the server does with a call it was allowed to
receive — it is a service the deployment chose, as a tool's own code is. A
server on stdio is a child of the engine, not of an agent: it runs with the
engine's rights (not confined) and sees `PATH` and the variables its entry
names, nothing else of the engine's environment.

### A person's chat session and the agent

What crosses: a person's word, under the identity the chat platform vouches
for, into an agent that may act in other systems with that person's own
account (connected accounts). A chat session lives for months; the systems
behind the agent may sign their people in every day, with a second factor.
Whoever holds the chat holds the agent's hands for as long as the chat does.

Enforced by: nothing in the engine by itself — the platform's session is the
platform's. An application that wants the agent held to the systems' bar
puts a `TurnAdmission` in front of its turns (`ports.admission`,
[building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md#composition-notes-from-the-field)): no turn runs
for a person whose sign-in at the identity provider — a connection, with the
moment it was made — is older than the rule allows, and the person is sent to
sign in by a link that reaches them alone, wherever they wrote. The rule may
hold one gateway and not another (`AdmissionByGateway`): a chat beside a
system that signs its people in itself. A click is asked the same as a
message — an approval, an answer to the agent's question, a widget, a form, a
screen — so a person whose sign-in lapsed cannot answer the cards of a turn
that runs without them (a scheduled one); the card stays for after they
sign in.

Does not hold against: a person who holds both the chat and the identity
provider's session, and — on its own — a tool the agent calls with the
deployment's credential rather than the person's. It bounds what a stolen
chat session is worth, to the sign-in's lifetime; it does not make the chat
platform's session short.

### An outside agent and the person behind it

What crosses: an MCP client's call — another model's program, in a person's
IDE or in a system of its own — into an agent here, as that person
([mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)). The client holds a token the person signed
in for and consented to; it speaks for them while the grant stands — twelve
hours unused, a week at most.

Enforced by: the token — issued only after a sign-in at one of the
deployment's connection providers and a consent page that names the client
and is bound by a cookie to the browser that signed in, to a client the
operator listed, for a redirect address that is the client's
own (loopback, or one listed); PKCE on the code, the code single use, the
refresh token rotated and the grant ended when one is presented twice, and the
application asked at every refresh whether the person still holds what the
grant gives; the scopes — a `read` token never sees a tool that would ask the person, and a
card its turn or a specialist's it asked would raise is refused, an `act`
token's confirmations go to the person in their chat and never to the client,
with the card signed as asked through the client; the conversation key,
which carries the subject, so a handle names only the person's own (and any
client of the person's, holding a token of theirs, may read a turn of theirs
— the conversation is the person's, not the program's); and the
turn's own doors — entitlement, the tool server's allowlist, the gate — as for
a turn from any gateway.

Does not hold against: the person themselves, who hands the agent's words to
the client's model and that model's words to the agent; a client that keeps
the person's token where another program on their machine can read it; and a
stolen token for the rest of its hour (an hour at most: `/revoke` ends it,
and so does ending the grant).

### The deployment and the outside

What crosses: chat traffic (the engine holds a bot token per agent and calls
the platform; Mattermost calls back with button clicks and slash commands;
Slack delivers them down a socket the app holds), model traffic (the runtime
to the provider), the engine's own doors for your programs (the WebSocket and
HTTP gateways, token-authenticated), and whatever the runtime's shell reaches
on the network. With connected accounts configured, two more: people's
browsers reach the callback listener (`CONNECTIONS_PORT`), and the engine
calls each provider with people's own tokens.

Enforced by: tokens on every door the engine opens — the replicas' own routes
on the hub's port included, where one shared `REPLICA_TOKEN` is what tells a
sister process from anyone else the balancer lets through, and a turn's secrets
are left behind when a turn is forwarded — including a secret segment
on the paths Mattermost calls back to (a callback carries no signature and
says who clicked, so the path is what proves it came from the platform); a
private network per agent container; the browser on a network that cannot
reach the chat server. The callback listener has no token — what proves a
request there is the single-use state it carries, issued to one person for ten
minutes, and the page sets no cookie and sends no referrer.

A program on the ws or http gateway may name the folder an agent's process
works in (`cwd`) only inside the roots the operator gave that service or
caller (`WS_SERVICE_ROOTS__<NAME>`, `HTTP_CALLER_ROOTS__<NAME>`; none by
default, so none may be named). The folder must exist and is resolved, links
included, before it is compared with the roots, so a link cannot lead out of
them; a later message that names none is checked against the roots again.
A confined process may write in the folder, and for that turn `send_file`
and a task's files may take a file out of it, so a root is a grant of write
and send access to the agent — name one the agent is meant to change. On `codex` it
is more: Codex also takes the skills a project keeps there (`.agents/skills/`,
`.codex/skills/`) and has no switch to stop it, so the project's skill
descriptions reach the model and a message naming one as `$<skill>` puts its
text in the turn (the project's `AGENTS.md` and `.codex/config.toml` are not
applied).

With `runtime.project_instructions` on (off by default) the text of the
folder's `AGENTS.md` and `CLAUDE.md` goes into the system prompt, read by the
engine; the setting runs nothing of the project. The engine is not confined, so it opens
them from the folder down and follows no link out of it: a file planted as a
link to one the process may not read is left out, and the log says `… not read: AGENTS.md: a link out of the folder,
to …`. The text is quoted with a code only this engine
process can work out, so it cannot end its own quote. Does not hold against: what the
text asks for. A project from somewhere else may try to steer the agent, and an
agent that may write in the folder may change what it is told in later turns
and conversations — within `runtime.tools`, `runtime.confirm` and the
confinement, which hold whatever a prompt says. Nor does it keep the text
itself from the agent's other conversations: on `pi` it is on the process's
command line, which a neighbour with a shell can read, confined or not, and on
`antigravity` in the agent's kit.

Does not hold against: outbound traffic from an agent's shell. Nothing in the
engine restricts egress. A deployment that needs to is a deployment that
adds a proxy or a firewall around the containers (a `compose.d/` drop-in can
set `HTTPS_PROXY`/`NO_PROXY` on the services and `pi` honours them) — the
engine will not pretend to do it from inside.

## Where data goes, and how long it stays

What leaves, and what is kept. "The provider" is whichever model endpoint the
deployment configured; the engine makes no model calls itself.

| data | goes to | kept where | for how long |
|---|---|---|---|
| messages the agent is given (its own conversation, replayed history, the sender's name) | the provider, inside the prompt | the runtime's session file, per conversation | until deleted (`impi sessions`), or `SESSION_RETENTION_DAYS` when set |
| attachments people send | the provider only if the runtime shows them (images, inline); otherwise the path | the engine's data volume | `ATTACHMENT_RETENTION_DAYS` idle days of the conversation, 14 by default; at most `ATTACHMENT_CONVERSATION_MAX_MB` per conversation |
| tool results (a channel's posts, a ticket, a file's content) | the provider, as the model reads them | the session file, as part of the conversation | as above |
| tool **arguments** | nowhere beyond the engine | the inventory, as the [tool trace](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md) | `TOOL_TRACE_RETENTION_DAYS`, 14 by default |
| tool **results** | — | **never stored** by the engine | — |
| a built-in call's `title` and `locations` on `tool.started` — the runtime's own line for the call, which may be a whole command line (Claude Code's `Bash`) or the URL it fetches, and the paths it names | an http caller or a ws service (protocol 2) following the conversation — journaled like a card's arguments, which its `confirmation` event carries | the turn's journal, in the engine's memory | ten minutes past the turn (500 events per conversation on ws) |
| telemetry (a turn ended, a tool ran, what it cost — names, ids, numbers, outcome words) | the log, and with `TELEMETRY_OTLP_ENDPOINT` the tracing collector named | the collector's | the collector's retention |
| what a runtime's built-in tool did — the text it returned, a command's output, a change to a file (`ToolOutput`) | a ws service that speaks protocol 2, asked for `tool_output`, and is allowed it by the operator (`WS_SERVICE_TOOL_OUTPUT__<NAME>=true`; none by default) — the one path a tool's result takes out of a turn, so a value the agent was granted may be in it; only the runtime's built-ins, never the engine's typed tools; never a chat, a journal, the tool trace, the telemetry, OTLP or the history | nowhere: not journaled, not replayed, dropped while the service is away; each text cut at 100 000 characters | — |
| the text as the model writes it, and the model's reasoning (`TextDelta`, `ThoughtDelta`) | a ws service that speaks protocol 2 and was granted them — each kind only as far as the operator allows the service (`WS_SERVICE_DELTAS__<NAME>`: `text`, `thoughts`; none by default); never a chat, a journal, the tool trace, the telemetry, OTLP or the history | nowhere: not journaled, not replayed, dropped while the service is away | — |
| telemetry **content** — what the person wrote, what the agent answered, tool arguments — only with `TELEMETRY_CONTENT=text`, scrubbed of the turn's secrets and of what looks like one (a heuristic, as the log scrub is: a secret in prose or under an innocent name passes), cut at 8000 characters; tool results and the model's thinking never as fields, though an answer may quote one | the same log and collector | the collector's | the collector's retention |
| a scheduled task's prompt, who set it, the application's note on it (`data`) | the provider, at each run (the prompt) | the inventory | until the task is removed, or thirty days after a one-off finished |
| an MCP client's call: what was asked of the agent (as a digest), the turn's steps, and the agent's answer to it ([mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)) | the client's model, as the call's result | the inventory (`mcp_turns`), so any replica answers a poll or a wait | ten minutes after the turn ends |
| who said what to whom (conversation ↔ session, last user; for a `claude`, `codex` or `antigravity` conversation the runtime's own session id and the mode a client chose) | nowhere | the inventory | until the session is deleted |
| the broker's ledger (which agent asked for which secret, the command, the decision) | nowhere | the broker's own database | until removed by hand; never holds a value |
| people's connected accounts: tokens (sealed), and the account's id, username, name, email and the userinfo fields `CONNECTION_ACCOUNT_EXTRA__<NAME>` names (a groups claim), readable | the provider, on each call a tool makes as them | the inventory | until they disconnect, reconnect, or a 401 ends it |
| the engine's log | stdout, whatever captures it | the container runtime's log | the runtime's rotation policy |

Two things to know about the session files: they are plain JSONL on the data
volume, a directory per conversation, readable by anything unconfined running
as the engine's user (and by nobody else: the directories are 0700, like the
inventory's 0600; a confined process reaches its own conversation's only), and they are the agent's
memory — deleting one is how a conversation is forgotten. `impi sessions
purge-idle --days N` is the knife, and `SESSION_RETENTION_DAYS=N` makes the
engine use it at every start.

## Where the credentials live

| credential | where | readable by |
|---|---|---|
| the chat platform tokens, one per agent | `conf/.env` on the host, bind-mounted into the engine, mode 600 | the engine; an unconfined agent with `read` |
| the gateway tokens for your programs (`WS_SERVICE_TOKEN__*`, `HTTP_CALLER_TOKEN__*`) | `conf/.env`, in the clear | as above |
| the model provider's login | `~/.impi/pi/agent/auth.json` on the host (mode 600, directory 700), mounted into the engine as pi's home and into each agent container as that one file, read-only | read: every runtime process; written: the engine (which refreshes the login) and unconfined processes |
| a custom endpoint's key (`LLM_API_KEY`) | `conf/.env`; passed to each runtime in its environment (a `claude` agent reads it as `ANTHROPIC_API_KEY`, a `codex` agent as `OPENAI_API_KEY`, an `antigravity` agent as `GEMINI_API_KEY`; a key Codex stored in its home is removed before each start) | every agent's runtime — or, as `AGENTS_LLM_API_KEY__<AGENT>`, that agent's alone |
| a `claude` agent's sign-in (a Claude subscription or Console account) | `{DATA_DIR}/homes/<agent>/claude/` on the data volume, directory 700, written by `impi runtime login <agent>`; nothing of the engine's reads it | that agent's processes; an unconfined neighbour with a shell |
| a `codex` agent's sign-in (a ChatGPT account) | `{DATA_DIR}/homes/<agent>/codex/` on the data volume, directory 700, written by `impi runtime login <agent>`; the engine reads only `auth.json`'s `auth_mode`, to remove a stored key, and asks Codex's own `codex login status` for the start-up report | that agent's processes; an unconfined neighbour with a shell |
| an `antigravity` agent's sign-in (a Google account) | `{DATA_DIR}/homes/<agent>/antigravity/` on the data volume, directory 700, written by `impi runtime login <agent>`, never in the desktop's keyring; the engine looks whether the file is there and does not read it | that agent's processes; an unconfined neighbour with a shell |
| the agents' broker certificates | `~/.impi/certs`, mounted into the engine (or one each into its container) | see [secrets.md](secrets.md) |
| the operator's broker certificate | `~/.impi/operator`, mounted into nothing an agent runs in | the operator |
| the store's unseal key and the broker's credential | `~/.impi/ward-recovery.txt` on the host, mode 600, mounted into nothing | the operator |
| the tool token and session proof | the runtime's environment, minted at spawn | the process; an unconfined neighbour with a shell |
| a person's model-provider token, when a conversation runs on their account | the store, sealed, as every connected account; put on a request by the model proxy in the engine | the engine; never the agent's process |
| people's connected accounts (access and refresh tokens, and a credential the person entered on the engine's form — once, in the form's body, over the TLS the operator terminates in front of `CONNECTIONS_PORT`, never through the chat) | the inventory, sealed with `CONNECTIONS_KEYS` (Fernet) | the engine; the database alone reads whose and which account and the userinfo fields kept beside it, not the tokens. The key is in `conf/.env`, so an unconfined agent with `read` has both — the tokens never enter an agent's process otherwise ([connections.md](connections.md)) |
| the OAuth applications' secrets (`CONNECTION_CLIENT_SECRET__*`) | `conf/.env`, in the clear | the engine; an unconfined agent with `read` |
| the inventory database's password, when it is on a server (PostgreSQL, MySQL, an authenticated MongoDB) | the overlay's `IMPI_POSTGRES_PASSWORD` / `IMPI_MYSQL_PASSWORD` / `IMPI_MYSQL_ROOT_PASSWORD` in `~/.impi/compose.env` on the host, in the clear; in `DB_URL` in the engine's environment, or in `conf/.env` for a database you run yourself | the engine; the engine's own agents, which inherit its environment; an unconfined agent with `read` or a shell. `impi doctor` prints the URL with the password masked. The database publishes no port to the host |

The engine's own configuration is the soft spot of an unconfined agent: one
file, every token, readable by any such agent with a shell. The broker exists
so that the credentials that *matter* — the ones an agent uses on your behalf
— are not in that file at all.

## Hardening checklist

What is on by default, what is a choice, and what the engine leaves to you.
Read the first table as the baseline every deployment has; the second as the
decisions an operator makes.

**Always on**

| control | what it does |
|---|---|
| the tool allowlist (`runtime.tools`) | a tool not named does not exist for the agent — built-ins included |
| the process environment is granted, not inherited | a user's agent gets a base set plus the names the deployment (`RUNTIME_ENV__*`) and its profile (`runtime.env`) grant; the engine's tokens never reach it. `support` is the exception, as part of the engine |
| `PI_OFFLINE=1` on every runtime process | no version check, model-catalog refresh, tool download or package install from the runtime; requests to the model's provider — prompt-cache warming among them — are not affected |
| explicit skills (`--no-skills` + the profile's list) | no ambient discovery; a skill's scripts run only for agents given it |
| explicit extensions (`RUNTIME_EXTENSIONS`) | an `_extensions/<name>` loads into every agent only when the operator names it; a directory any agent with `write` can add to decides nothing |
| server-side confirmation (`requires_confirmation`) | asked in the engine, before the tool runs; fails closed with no gate |
| a built-in asked about (`runtime.confirm`) | held by the runtime, asked through the same gate, windows and ledger; fails closed with no gate, nobody to ask, or no tool server. On `antigravity` in every mode; on `claude`/`codex` only while the session is in a mode that asks — always, unless `runtime.session_control` lets a client choose another |
| per-agent token + per-session proof | a call names an agent and proves a conversation; constant-time checks; a call naming no session is refused |
| which agents a conversation may ask (`Entitlement.agents`) | the application names, per person, the agents a conversation may hand a task to; an agent outside the list does not exist for that turn — `list_agents` leaves it out and asking it is refused as asking an agent that does not run here — so a team's agent answers its team alone, and its words and model never reach anyone else. `None` leaves the agent's profile (`trusted_agents`, the roster) to decide |
| a tool's confirmation is addressed to the person who asked | a stranger who talked the model into a call in a shared channel cannot approve it; `TOOL_APPROVERS` names people instead. Where other people read, the card is shown to the asker alone (an ephemeral post, on Slack and Mattermost, on the gateway they spoke through): the call's arguments — what the model wants to do with the person's rights — are not put in front of the room; a copy on another gateway, and a Mattermost bot without `create_post_ephemeral`, still get it in the open, the latter with a warning in the log |
| a shared conversation per person (`CHANNEL_CONVERSATION_PER_AUTHOR`, `AuthorKey`) | in a channel or a thread each person who speaks to the agent has a session of their own: a batch is never several people's, a turn never runs with one person's credentials for another's words, and what the model learned with one person's rights is not retold to another. Off by default; turn it on wherever an agent acts with people's own credentials — connected accounts, turn secrets — in rooms others read |
| the model credential is read-only to every agent process | `pi` runs a key beginning with `!` on every model request, so no confined process or agent container can write the file; the engine refreshes an OAuth login an hour before it expires |
| the shared-process warning | at startup and in `impi doctor`: which user agents with a shell run unconfined in the engine's process space, and each agent's confinement level |
| `returns_untrusted` wrapping | other people's text arrives marked as such |
| the prompt envelope is tagged per turn and quotes are escaped | a message cannot close a context block or pose as another speaker; the model is told so in its system prompt |
| contained card text | what a caller supplies is content, never structure (newlines, fences, bidi) |
| the trace keeps arguments, never results | a granted value cannot surface in the inventory |
| what is kept on disk is the owner's alone | session directories 0700, the inventory and its log 0600, tool manifests and attachments 0600; the engine runs with `umask 077` |
| the services run in boxes: read-only root, `/tmp` in memory, no capabilities, `no-new-privileges`, `pids_limit` | the engine, every agent container, the broker; the browser adds seccomp |
| non-root images; base images pinned by digest; the runtime and the browser tool from a lockfile with integrity hashes, install scripts ignored; Python dependencies locked with hashes | the image is what the release says it is, and nothing runs at build time that nobody reviewed |
| skill installs shown file by file and pinned to a commit | nothing lands unseen; `update` shows old and new; unencrypted sources (`http://`, `git://`) are refused |
| every door compares its token in constant time | the http and WebSocket gateways, the tool server, the agent host relay, the session proof |
| the log names, it does not replay | a click's token is logged by its first characters; a command's text only at DEBUG; every line of the engine's and the broker's log goes through `crucible.redaction` first, which replaces what looks like a token, a proof, a password, a receiver's secret path or a private key — a heuristic that narrows a leak, not a licence to log a secret |
| the callback receivers answer only under a secret path | a Mattermost callback carries no signature and names its own user; `INTEGRATIONS_SECRET` (engine) and `WARD_CALLBACK_SECRET` (broker) are what make that claim one only the platform can make |
| no MCP in the runtime (`--no-mcp` on every process), no plugin-bundled servers; an MCP server's tools come through the engine, pinned ([mcp.md](mcp.md)) | the runtime's tool surface is the manifest and nothing else: an `mcp.json` in the runtime's own directory or in a profile's `.pi/` starts no server and adds no tool |

**Your decisions**

| decision | default | when to change it |
|---|---|---|
| a shell (`bash`, `read`) in an agent's allowlist | the profile's choice | give it only to agents whose input you trust, or isolate them — or have a person asked about its calls (`runtime.confirm: [bash]`; on `claude`, a command Claude Code judges read-only runs unasked) |
| a client choosing a `claude`/`codex`/`antigravity` agent's session mode and running its runtime's commands (`runtime.session_control`) | off | an agent on a personal machine or behind a client you trust — in a mode that does not ask, `runtime.confirm` and the home and no-file refusals stop holding for that session (on `codex` the allowlist too, for writes), only confinement does; read [the cost](creating-agents.md#what-turning-it-on-costs) first |
| a ws service's tool output (`WS_SERVICE_TOOL_OUTPUT__<NAME>`) | off | a client that shows what a command printed or a file changed, run by people who may see what the agent's tools return |
| [confinement](configuration.md) (`RUNTIME_CONFINEMENT`, `runtime.confinement`) | `conversation`; `support` `off` | `agent` when an agent's conversations must share files; `off` only for an agent you trust with everything its user can reach |
| [the confinement mechanism](gvisor.md) (`RUNTIME_CONFINEMENT_MECHANISM`) | `landlock` | `gvisor` where people you do not trust can make an agent run code and the engine runs on a machine or VM of its own: a fault in the machine's kernel is then no longer one system call away. Not in the compose install |
| [a container per agent](agent-containers.md) | off | more than one agent, and not all of them equally trusted |
| [the secret broker](secrets.md) | off | any credential an agent should use on your behalf |
| the broker's unattended unlock | off | a scheduled task needs a secret while nobody is awake — read the trade first |
| `WARD_APPROVERS` | — | the people on it can reach every secret some agent may; keep it short |
| `TOOL_MAX_GRANT_S` / a policy's `--max-grant` | 15 min / 1 h | how long "allow for…" may leave a tool or a secret open; `TOOL_MAX_GRANT_S_BY_GATEWAY` gives a gateway a ceiling of its own — `0` for one where a cloud model asks, so every call from there is read |
| the [browser](browsing.md) | off | one browser serves every agent; cookies are shared between them |
| egress | unrestricted | a proxy or firewall around the containers when the agents must not reach arbitrary hosts |
| who answers a tool's confirmation (`TOOL_APPROVERS`) | the person who asked the agent | name the people instead when the asker should not be the one deciding |
| retention (`ATTACHMENT_RETENTION_DAYS`, `TOOL_TRACE_RETENTION_DAYS`, `SESSION_RETENTION_DAYS`) | 14 / 14 / never | data classification says so |

## Known limits

Things the design does not solve, stated so nobody relies on them by accident.

- **A connect link forwarded to somebody else.** Whoever holds a connect link within its ten minutes finishes it under the person it was made for. For an OAuth provider the lure is the provider's own consent page; for a credential provider it is the engine's form, on the deployment's domain — so the form names whom the link was made for, and `CONNECTION_MATCH_EMAIL__<NAME>` refuses an account whose email is not the person's. A system whose "who am I" names no email leaves the form's word as the only guard; `impi doctor` warns when the match is off for such a provider.
- **An MCP client is trusted with the agent's words.** What an agent answers
  through the MCP gateway goes to another model's program, which the person
  chose and the operator listed; what that program does with it — shows it,
  sends it on, acts on it — the engine cannot see. An `act` token's
  confirmations go to the person, not to the program, and `TOOL_MAX_GRANT_S_BY_GATEWAY=mcp=0`
  keeps every such call read; a `read` token gets the agent without the tools
  that ask — not without a runtime's built-ins that act without asking
  (`bash`, `write`, `edit`), which `tools_by_gateway: {mcp: [...]}` takes
  away where `read` tokens are handed out (a built-in in `runtime.confirm`
  asks, and is refused on a `read` token like any call that needs a yes). A grant lasts twelve hours
  unused and a week at most, and ends with `/revoke`, the application's
  `revoke(subject, grant_id)`, or its word at a refresh; a turn a replica was running when it stopped is failed,
  its conversation is not.
- **An MCP server on stdio runs as the engine.** It is a child of the engine
  process with the engine's rights and no confinement of its own — a service
  the deployment installed, trusted like the engine's code. A server that
  should see less runs over HTTP, elsewhere.
- **A trusted MCP server's words reach the model unreviewed.** `trust: trusted`
  takes the server's tool definitions as they come, at start and at every
  recheck; a server that turns hostile changes what the model is told. The
  default, untrusted, withdraws changed tools until a person looks.

- **Confinement needs Landlock.** A kernel without it (older than 5.13, or
  with Landlock left out of the boot's LSM list) runs every process
  unconfined — the engine warns at startup and in `impi doctor`. There, an
  unconfined neighbour with a shell reads the tool server's secrets, and the
  boundary is the container, not the secret. An older Landlock holds less:
  before Linux 6.2 (ABI 3) a confined process can still truncate a file its
  user may write, and before 6.12 (ABI 6) it can signal processes outside its
  domain. `impi doctor` prints the ABI.
- **Landlock does not stand between a process and the kernel.** A confined
  process makes every system call to this machine's kernel directly; a
  privilege-escalation fault there is a way out of the rules. The gVisor
  mechanism ([gvisor.md](gvisor.md)) answers that, where it can run.
- **Landlock does not restrict unix sockets.** A confined process connects to
  any unix socket its user may open — a container engine's, a database's, a
  desktop session's — whatever the file rules say: Landlock's rules cover
  files and TCP ports. Keep such sockets out of the engine user's reach, or
  use the gVisor mechanism, where a socket that was not mounted is not there.
- **A gVisor sandbox is not a wall around what it is given.** The sandboxed
  process reads the files, the environment and the credential it was handed,
  and reaches the internet on every port; nothing bounds its memory or CPU;
  and gVisor has had escapes of its own — the engine refuses releases known to
  be affected and cannot know of the next.
- **An engine inside a gVisor pod has no confinement between conversations.**
  gVisor around a whole pod (a Kubernetes `RuntimeClass`) protects the node
  from the pod; inside it there is no Landlock and no sandbox per process, so
  every agent's process runs unconfined whatever its level. The engine says so
  at startup and in `impi doctor` (`impi health` in a source checkout).
- **Confinement restricts TCP ports, not addresses.** A confined process
  connects only to the ports named (`RUNTIME_NETWORK_PORTS`, 443 and 80 by
  default, and those of the services its environment points it at) — so the deployment's
  databases, hubs and receivers on ports of their own are out of its reach —
  but on a port it may use it reaches every address: the internet on 443, and
  anything of the deployment's that listens there. Landlock knows TCP alone:
  UDP, and so DNS, is open. Network rules need Landlock ABI 4 (Linux 6.7);
  before that the files are confined and the network is not, and the startup
  line says so.
- **On `pi` a folder a client names runs code of its own.** The process is
  started in it with the folder's files trusted (`--approve`, meant for the
  profile directory), so an extension in its `.pi/extensions/`, or one its
  `.pi/settings.json` names, runs with the agent's rights as the process starts,
  nobody asked. A project from somewhere else brings one along; an agent allowed
  only to write there can plant one and have the shell its profile left out. The
  confinement holds what it runs, where it is on. Give roots
  (`WS_SERVICE_ROOTS__<NAME>`, `HTTP_CALLER_ROOTS__<NAME>`) to a client of `pi`
  agents only over folders you trust. The other runtimes run nothing of a
  folder's.
- **An agent at `off` is unconfined**, and so is `support` unless its profile
  says otherwise; the engine names the user's agents concerned.
- **A `codex` agent's subagents are not switched off.** Codex starts
  subagents of its own and has no setting to stop it; their writes are
  answered from the agent's allowlist like the agent's own, and they run in
  the same process and home, under the same confinement.
- **An `antigravity` agent's live session proofs are in its home**, where the
  program itself writes them; its other conversations' processes could read
  them, though not through a tool of the model's.
- **An `antigravity` agent keeps one tool no list removes.** `manage_task`
  lists and stops background tasks of its own conversation; with the shell off
  there are none. The version whose behaviour was checked is the pinned one:
  after a bump, check again that hooks, the ask rules and the refusal of its
  own agent hold.
- **`runtime.session_control` takes the gate away in a mode that does not
  ask.** On `antigravity` every mode asks, so there only the runtime's commands
  are the cost. With the setting on, a `claude` or `codex` session a client put in
  such a mode runs its built-ins without the engine being asked — no
  `runtime.confirm`, no refusal of a write into the home or of one naming no
  file, and on `codex` no allowlist for writes (its patch tool is always
  there; a `claude` session still has only the built-ins `runtime.tools`
  names); confinement alone holds. The runtime's commands run unfiltered,
  for anyone who can write to the agent — and for whatever a gateway takes
  for a person: a Mattermost incoming-webhook post, a model posting as the
  person through a connected account or an MCP server, an MCP client's
  message. Off by default; the log warns each time a session enters such a
  mode.
- **Who may choose a mode is the gateway's word, and coarse.** An http
  caller may set the mode of any conversation id within its realm — the
  route does not ask who started the conversation, as posting a message
  there does not. A ws service's `set_mode` keys the conversation as a
  direct one: an agent whose channel conversations are per author
  (`CHANNEL_CONVERSATION_PER_AUTHOR`) answers `no_session` for those.
- **A program's worker leans on Landlock too.** Without it, `run_python` runs
  within its interpreter's own boundary alone (the engine says so once), and
  so it does where `crucible-confined-monty` is not installed; below Landlock
  ABI 4 (Linux 6.7) the worker's files are confined and its TCP is not. UDP
  is never Landlock's, though the interpreter has no socket to use it with.
  Under the gVisor mechanism the worker runs in a sandbox with no network
  instead, and a sandbox that does not start fails the program.
  What a program reads stays within what the agent may read — it can read
  more of it, faster, which is its purpose.
- **One browser for every agent.** Per-agent browser contexts are not
  implemented; what one agent logs into, another can use.
- **The broker binds an argv it is told.** `secret-exec` runs the command it
  declared, so for an honest caller the card shows what runs; anything else in
  the container can claim any argv. A rule narrows what an honest caller may do
  quietly and is worth nothing against a compromised container.
- **The runtime's login is shared.** Every agent on the deployment's login
  calls the model as the same account and can read it — use it, or copy it.
  Only the engine and unconfined processes can write the file: a confined
  process and an agent's container get it read-only, because `pi` runs a key
  that begins with `!` on every model request. An unconfined agent (`off`)
  could still plant one; `pi` is then not started anywhere until a fresh
  login replaces the file, but processes already running would read it. An
  API key is different: `AGENTS_LLM_API_KEY__<AGENT>` puts a key in one agent's
  environment and in no other's (the engine's own agent, which inherits the
  engine's whole environment, excepted) — where an agent answers with a model
  whose key must not reach the rest, that is the setting; the login file is
  read by every process still.
- **The engine does not restrict egress** and does not encrypt session files
  at rest; both are the deployment's.
- **Connected accounts act where the conversation is one person's.** The
  panel opens in a direct message only; the tools act in a direct message
  with the agent, or in a channel, or a thread in one, kept per author
  (`CHANNEL_CONVERSATION_PER_AUTHOR`), where the turn is the author's own —
  never in a conversation several people share, whom a turn there would act
  for being unsettled. They are not offered at all
  on the ws and http gateways, whose user ids are whatever the calling program
  says, nor in a scheduled turn — unless the application's `TurnHook` proves
  the person again and gives the turn their scope right before it runs
  ([tasks.md](tasks.md)); impi wires none. A connection outlives its owner's chat
  account until they disconnect or the provider revokes it, and what the
  provider said of the person at the connect (`account.extra`, a groups
  claim) stays as said until they connect again: a group taken away at the
  provider is still in the record, so a rule that reads it decides on the
  connect's groups, not today's.
- **Prompt injection is bounded, not eliminated.** The allowlist, the gate and
  the broker decide what a talked-into agent can do; nothing decides whether
  it was talked into it.

## Reporting a vulnerability

See [`SECURITY.md`](../SECURITY.md) at the repository root.

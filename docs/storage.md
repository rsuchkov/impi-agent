# Storage

The engine keeps two very different kinds of state, and knowing which is which
is the whole point of this page. One of them can be moved off the process. The
other cannot, today, and no setting here changes that.

## The two kinds

**The inventory** is what the engine knows: which conversations exist and which
runtime session each maps to (and, for a `claude`, `codex` or `antigravity` agent, the id
the runtime resumes the session by and the mode a client chose for it),
scheduled tasks and their run history, the
scheduler's heartbeat, approval windows and the ledger of what was asked,
pending forms and unclicked widgets, the agent registry, and people's
connected accounts. This is the part with a backend setting: a SQLite file by
default, or a PostgreSQL, MySQL or MongoDB server.

**Conversation memory** is what an agent remembers. That belongs to the runtime,
which keeps it as session files on disk — under `{DATA_DIR}/sessions/` in the
engine (a directory per agent, and in it one per conversation), or inside the agent's own volume when it has a container of its own.
There is no remote backend for it. An agent whose files are gone starts the
conversation again from nothing, whatever the inventory says.

The split is deliberate and predates the choice of backend: the inventory is
recomputable bookkeeping — a session id is *derived* from `(agent,
conversation)`, never invented — while the memory is the actual content of a
relationship with a person. One thing in it is not recomputable: a `claude`
or `codex` agent's runtime keeps the transcript itself, under an id of its
own, and the engine notes that id on the conversation's record (below). With
the inventory lost, a pi conversation still resumes from its files; a
`claude`, `codex` or `antigravity` conversation starts a fresh session of the runtime, its
history in the chat replayed as for a new one.

**A runtime's own files** are a third thing, beside both: what a runtime keeps
for itself for one agent — its sign-in, its settings, the transcripts it
writes by its own rules. They live in the agent's *home*,
`{DATA_DIR}/homes/<agent>/<runtime>/` (0700, made when first needed), which
the runtime's process may write and nothing of the engine's goes into, but for
the settings an `antigravity` agent takes only from a file there. Today
that is a `claude` agent's `CLAUDE_CONFIG_DIR`, a `codex` agent's
`CODEX_HOME` and an `antigravity` agent's `HOME`: `impi runtime login <agent>` writes the login there, and the
adapter keeps its sessions there (Codex its state databases too). What the
engine does in a `codex` home is take away, before each process starts, what
Codex would read there as its own — `config.toml`, `AGENTS.md`,
`AGENTS.override.md`, `hooks.json`, `skills/` — and a key Codex stored
([runtime-notes.md](runtime-notes.md#codex-acp)). Which
adapter session a conversation is, the engine notes in the inventory, on the
conversation's record — `resume_id`, `session_mode` (the mode a client chose,
`runtime.session_control`) and `resume_noted_at` — where no process of the
runtime can write; the engine's `{DATA_DIR}/sessions/<agent>/<conversation>/`
holds nothing for such an agent. Forgetting the conversation asks the
adapter to delete the session its note names, then drops the note; deleting
the conversation's record takes the note with it; the home itself is kept
until an operator removes it — and so is a transcript in it that no note
names (the note lost with the inventory, or kept in a file the engine no
longer reads, `acp-session.json` in the conversation's directory): nothing
the engine does deletes it, so remove it by hand. Beside the home, and not
in it, the engine keeps what it hands the runtime to read:
`{DATA_DIR}/homes/<agent>/claude-skills/`, the agent's skills laid out as a
Claude Code plugin, and `{DATA_DIR}/homes/<agent>/codex-skills/`, laid out
for Codex (`.agents/skills/`), each rebuilt whenever a process starts — the
engine's to write, the process's to read. A pi agent has neither: pi's own files are the
deployment's one `~/.pi/agent` (the login) and the conversation memory above.

Under [the gVisor mechanism](gvisor.md) `{DATA_DIR}/sandboxes/` (0700) holds
a directory per running sandbox — its description, with the process's
environment in it — removed when the process ends, or by the next sandbox to
start after a launcher was killed. Nothing there is worth backing up.

**On disk, both are the owner's alone.** The SQLite file (with its write-ahead
log, and the copy left beside it when an earlier version's file is adopted) is created 0600, the runtime's session directories 0700, the tool
manifests 0600 (an agent's, and a conversation's own when it is entitled to
less — forgotten with the conversation), attachments 0600 under 0700 directories — whatever the
process's umask: a wider one found on disk is narrowed — the inventory and
the manifests at start, a session directory when its agent runs, attachments
as they are written. The engine itself runs with `umask 077`. Neither kind is encrypted
at rest; that is the volume's or the disk's to do.

**Conversation memory is kept until somebody deletes it**, unless you say
otherwise: `SESSION_RETENTION_DAYS=N` makes the engine forget, at startup,
every conversation idle for N days or more — its record, the runtime's memory
of it (pi's files; a `claude`, `codex` or `antigravity` agent's session, deleted on the adapter's side, or by the program's own command)
and the files it received, what `impi sessions purge-idle --days N`
does by hand (`impi sessions delete` takes the conversation's scheduled tasks
along too; the purge leaves them). An agent in a container of its own keeps its memory in that
container's volume, and its container is asked to forget it; while the
container does not answer the conversation is kept, record and all, and the
next sweep tries again.
A conversation an agent with `delegation_session: per_conversation` keeps for
another's tasks (`delegated:<asker>-<digest>` in `impi sessions list`) idles
and is forgotten on its own clock; `impi sessions delete` of the asking
conversation takes it along at once.
The attachments alone have a shorter life: `ATTACHMENT_RETENTION_DAYS`
([files.md](files.md)) takes a conversation's files once it has been idle that
long, record or no record.

## Choosing a backend

| | SQLite (default) | PostgreSQL / MySQL | MongoDB |
|---|---|---|---|
| `STORE_BACKEND` | `sqlite` | `sql` | `mongo` |
| where it lives | a file under `DATA_DIR` | a server | a server |
| extra dependency | none | `asyncpg` / `asyncmy` (shipped in the engine image) | `pymongo` (shipped in the engine image) |
| extra container | none | one | one |
| what it buys | nothing to run | the engine stops owning state it cannot lose | the same |

SQLite is the right answer for a deployment that lives on one host and keeps a
volume. It needs nothing installed, and `impi update` carries the file across a
release.

A server is the right answer when the engine should be replaceable: several
replicas, or a scheduler that may be rescheduled onto another node. Its value is
not speed — the inventory is small and no backend is a bottleneck — it is
that no conversation, task or approval is lost when the container is. Which
server is the one you already run: PostgreSQL and MySQL hold the very tables
the SQLite file does (one relational store, on SQLAlchemy Core, for all three),
MongoDB the same subjects as collections.

### What a server does not do

It does not make the deployment stateless. The agents still keep their memory in
files, so a pod that can be moved needs those files to follow it — a volume that
survives, mounted where the runtime writes. Turning this on and deleting the
agents' volumes gives you an engine that remembers every task and no
conversation — unless the application hands the history back
(`HistorySource`), which restores what was said, not what tools did.

## Turning it on

At install time the installer asks about MongoDB. PostgreSQL and MySQL are an
axis of their own, set in `compose.env` with the database's password (hex, so
it needs no escaping in a URL), and the stack brought back up:

```sh
# in ~/.impi/compose.env — one inventory at a time
IMPI_POSTGRES=1
IMPI_POSTGRES_PASSWORD=<openssl rand -hex 24>
# or
IMPI_MYSQL=1
IMPI_MYSQL_PASSWORD=<openssl rand -hex 24>
IMPI_MYSQL_ROOT_PASSWORD=<openssl rand -hex 24>
# or
IMPI_MONGO=1
```

```sh
impi start         # brings up the new database too; `restart` is the engine only
impi doctor        # says which inventory the engine actually reached
```

Each overlay (`deploy/compose.postgres.yaml`, `compose.mysql.yaml`,
`compose.mongo.yaml`) adds its database service on the deployment's own
network, publishing nothing to the host, and points the engine at it. To use a
database you already run, skip the overlay and set the settings directly in
`conf/.env`:

| Variable | Default | Purpose |
|---|---|---|
| `STORE_BACKEND` | `sqlite` | what kind: `sqlite`, `sql` or `mongo` |
| `DB_NAME` | `""` | which one: a file path on `sqlite` (default `{DATA_DIR}/impi.db`), a database name on `mongo` (default `impi`); unused on `sql`, whose URL names its database |
| `DB_URL` | `""` | where the server is: required on `sql` and `mongo`, unused on `sqlite` |
| `DB_COLLECTION_PREFIX` | `""` | on `mongo`, a prefix for every collection name (`sessions` → `engine_sessions`); letters, digits, `_` and `-`. Unused on `sqlite`, refused on `sql` |

On `sql` the URL names the driver, which is fixed per server — asyncpg for
PostgreSQL, asyncmy for MySQL — and the database:

```sh
DB_URL=postgresql+asyncpg://impi:<password>@db.internal:5432/impi
DB_URL=mysql+asyncmy://impi:<password>@db.internal:3306/impi?allow_public_key_retrieval=true
```

MySQL must be 8.0.13 or later. The engine makes its tables in that database on
first use; the account needs to create, alter and drop tables there. Two
engines on one server need a database each — or, on PostgreSQL, a role each
whose search path is a schema of its own (`ALTER ROLE <user> SET search_path =
<schema>`) — there is no table prefix.

On a server a key — a conversation's id, a task's name, a token — holds at
most 191 characters (an index on MySQL's four-byte text stays within its
limit), and PostgreSQL stores no NUL character in text; either is refused
with a sentence naming it rather than written cut. SQLite checks neither.

Three keys, and the first decides what the second means. Anything else a
backend needs goes in `DB_URL`, which is where a connection string already
carries a replica set, TLS or credentials:

```sh
DB_URL=mongodb://user:pass@a:27017,b:27017/?replicaSet=rs0&tls=true
```

On `mongo`, the fourth is for a database that is not this engine's alone — shared with
another engine, or with an application's own collections — and is empty by
default, so an existing deployment keeps its collection names. Set it before
the first start: changing it later is the same as switching backends (below),
the old collections stay where they were and nothing reads them. A library
application passes it as `open_store(..., prefix=…)`.

`DB_PATH` is the name `DB_NAME` had when SQLite was the only option. It still
works — a deployment that set it keeps opening the same file — but rename it:
on a server backend a key called `DB_PATH` names a database, which reads as a
mistake even when it is not.

A backend name that is not one of the three, `sql` or `mongo` without a URL,
a `sql` URL without its driver (`postgresql://…` rather than
`postgresql+asyncpg://…`) or of a database it does not run on (`postgres://`
is one: the name is `postgresql`), or a driver the image does not have, stops
the engine at startup with a sentence saying so. Two engines starting at once
on one server migrate one after the other under the database's lock; one that
waits for it longer than two minutes gives up, saying so. That is on purpose: the failure
this replaces is an engine that quietly opens a SQLite file nobody writes and
reports an empty stand.

## Upgrading and going back

The relational store keeps its tables at numbered revisions (Alembic, run from
the engine — there is no `alembic.ini` to keep) and notes the one it is at in a
table of its own, `crucible_schema_version`. On first use after an update it
brings the database to the newest; nothing is asked of the operator.

To move by hand — ahead of a rollout, or back before running an older
version that knows fewer revisions:

```sh
impi store migrate                    # to the newest
impi store migrate --to 0001          # to that revision, forward or back
impi store migrate --to base --yes    # drop every table of the inventory, and its rows
```

Going back drops what the later revisions made, rows and all, so it asks
first (`--yes` answers for a script). To roll back to a version that knows
fewer revisions, go back while still on the newer one, with the engine
stopped — a running engine checked its tables once and would go on querying
columns that are gone — then roll back:

```sh
impi stop
impi store migrate --to <the older version's newest>
# then check out and start the older version
```

Revision `0002` (v0.72.0) adds three columns to `sessions` — `resume_id`,
`session_mode`, `resume_noted_at` — empty on every row already there. Going
back to v0.71 is, with the engine stopped, `impi store migrate --to 0001`,
which drops them and the notes in them: v0.71 reads its own file instead, so a
`claude` or `codex` conversation goes on from the session that file noted
before the upgrade, when it is still there, and starts a fresh session of the
runtime otherwise. On MongoDB the same three are fields of the session
document, and nothing is migrated.

Revision `0003` (v0.76.0) adds `answers` to `approval_grants` — what a person
chose on a card's fields when they opened a window (an application's
`CardInputs`), empty on every row already there. Going back to v0.75 is, with
the engine stopped, `impi store migrate --to 0002`, which drops the column and
the answers open windows kept. On MongoDB it is a field of the grant document,
and nothing is migrated.

Going back to v0.65 on a SQLite file needs no `migrate` at all — it opens an
adopted file as it is (below), and `--to base` would only delete the
inventory. v0.65 knows no `sql` backend: a deployment on PostgreSQL or MySQL
cannot go back to it without leaving that database.

**A SQLite file from before the relational store** (v0.65 and earlier) has the
tables and no revision. The engine adopts it on first use: it copies the file
aside first (`impi.db.before-sql-<time>.bak`, 0600, beside it, and says so in
the log), then remakes every table it knows in the new shape and fills it
from the old one, so every row survives. Two tables get a key they did not
have — `approval_audit` (`seq`) and `owed_notices` (`id`), which SQLite used to
order by its hidden row number — filled in the order the file held them. A
table it does not know (an application's own) is left as it was. The version
before still opens an adopted file and can write to it, so `impi update`'s
rollback works; a server database is never adopted — one that already has
these tables and no revision is refused, as having come from somewhere else.

An old file that holds two conversations on one runtime key (a former, lossy
derivation collided them) is refused by name rather than adopted; delete one
of each pair with the version that made the file (`impi sessions delete`
there) and start again. Only a file no version since the runtime key became
unique has opened can hold such a pair.

## Switching an existing deployment

There is no migration between backends. Switching starts from an empty
inventory: the conversations are still in the chat platform and the agents
still have their memory, but scheduled tasks, approval windows, the ledger and
connected accounts do not come across — nor the note of which runtime session
a `claude`, `codex` or `antigravity` conversation is, so those start a fresh session once.
Recreate the tasks (`impi task add`),
re-approve what needs it, and expect everyone to connect their accounts again.

Switching back is the same in reverse — the SQLite file is left where it was, so
turning the overlay off returns to whatever it last held.

## Tables and collections

One per subject, the same name on every backend — a table on SQLite, PostgreSQL
and MySQL, a collection on MongoDB:

| Table / collection | Holds |
|---|---|
| `sessions` | conversation → runtime session; for a `claude`, `codex` or `antigravity` agent also the runtime's note of the session — `resume_id` (the id the runtime resumes it by), `session_mode` (the mode a client chose, `runtime.session_control`) and `resume_noted_at` (when the id was last noted), empty for the rest; fields of the session document on MongoDB, columns from revision `0002` on the relational store |
| `pending_interactions` | widgets awaiting a click (one-shot) |
| `pending_forms` | modal forms awaiting a submit |
| `held_cards` | confirmation cards a conversation holds on a gateway outside any turn of that gateway's (raised on another gateway), until their verdict |
| `owed_notices` | notices said to an `http`/`mcp` conversation while no turn of it ran, owed to the caller its last turn ran for until the next turn replays them, or for a day |
| `processed_posts` | dedup, so a redelivered message is not answered twice; forgotten after `PROCESSED_POSTS_RETENTION_DAYS` |
| `agents` | the registry, synced from profiles at boot |
| `tasks` | scheduled work; a finished task stays as history for `SCHEDULER_TASK_RETENTION_DAYS` |
| `task_runs` | run history, and which replica ran each |
| `scheduler_heartbeat` | one document; the scheduler's own liveness |
| `approval_grants` | windows a human left open, and one-call grants an application made (`ToolGate.grant_call`), closed as they are used; `answers`, what the person chose on the card's fields for the window (from revision `0003`) |
| `approval_audit` | the ledger of what was asked and how it came out |
| `tool_traces` | one turn's tool calls — arguments and outcomes, never results — for the trace button (`TOOL_TRACE_AFTER=button`) and the http gateway's `GET /v1/traces/{token}`; `owner` is the http caller (realm/user) the record is read by, empty for a chat widget's |
| `connections` | people's accounts connected at an OAuth provider, or a credential they entered: the tokens sealed (unreadable without the sealing key), whose and which account, when it was connected and last renewed (`renewed_at`) and what else the provider said of it (`account_extra`, JSON) readable; one per person and provider |
| `connection_links` | connects started and not yet finished — single use, gone after ten minutes (a TTL index; on the relational store purged when the next link is put); `sign_in` marks a sign-in, which stores no connection |
| `mcp_auth_requests` | authorizations in progress at the MCP gateway's authorization server ([mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)): what the client asked, who signed in, a digest of the code once consented — ten minutes, single use |
| `mcp_grants` | the tokens that server issued, as digests (access, refresh and the refresh before it), with the subject, the client, the scopes, when it was last refreshed and the grant's end — twelve hours from the last refresh, a week from the sign-in at most (a TTL index on MongoDB; on the relational store an expired row stays until the store's `purge_mcp_auth` runs, which nothing in the engine calls yet) |
| `mcp_turns` | the turns MCP clients' calls opened ([mcp-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/mcp-gateway.md)): which replica runs it, where it stands (state, step), what it answered (the agent's words, up to 100 000 characters) — read by every replica for a poll, a wait or a cancel; a running one kept a day from its last write, an ended one ten minutes (a TTL index; on the relational store purged when a turn ends and on every task call) |
| `usage` | what every turn cost at the model, as the runtime reported it — agent, person, when, tokens by kind, the dollar estimate — summed by day for the budgets (`runtime.budget`); rows older than `USAGE_RETENTION_DAYS` go at startup |
| `delegations` | tasks agents handed one another: whose turn asked and from which conversation, whom it went to, the task, the person behind it, how it ended and what came back (`answer`, up to 20 000 characters); `trusted` says it went with no card to an agent the asker trusts |
| `leases` | what runs in one process at a time: a gateway's connection (`gateway:<kind>:<agent>`), a replica's liveness (`replica:<id>`, the holder its address) |
| `conversation_owners` | which replica serves which conversation; an owner whose `replica:` lease lapsed is replaced |

The indexes are created on first use (the relational store's by its
revisions) and are load-bearing rather than an optimisation: they are what makes a claimed occurrence unable to fire twice,
a replayed message a no-op, and a second connect of one person to one
provider a reconnect rather than a duplicate. A deployment that dropped them would not slow down,
it would double-fire.

On MongoDB, one of them changed shape once: `sessions.runtime_session_id` became **unique**
(a tool call names that key alone, so two conversations must never share one).
Mongo will not change an index's options in place, so a deployment from before
the change has to drop the plain index by hand before updating — the engine
refuses to start until it is gone:

```
db.sessions.dropIndex("runtime_session_id_1")
```

## What stays on SQLite regardless

The secret broker keeps its own database — policies, windows and its ledger —
and it is not affected by this setting. It is the same relational store, on a
file of its own, with its policies table beside the library's. It is a separate process with a
different threat model, and its state is small, local and deliberately not
shared. See [secrets.md](secrets.md).

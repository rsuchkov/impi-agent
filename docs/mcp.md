# MCP servers

An agent's tools can come from an [MCP](https://modelcontextprotocol.io)
server — GitHub, a tracker, a service a colleague's team runs — without a line
of engine code. The operator declares the server once; an agent names its
tools in `runtime.tools` like any other tool, and gets them with everything
the engine gives a tool: the allowlist, a conversation's entitlement, a
confirmation card, the trace, the result marked as a stranger's words.

The engine is the MCP client. The runtime never talks to a server (`pi` keeps
`--no-mcp`): a tool named `mcp__<server>__<tool>` is a tool of the engine's
registry that, when called through the tool server, calls the server. What a
server says about its tools is **pinned** when the server is declared and
advertised to the model from that snapshot, not from whatever the server says
today — a description is text the model reads as an instruction.

## Declare a server

```
impi mcp add github --url https://mcp.github.example/mcp \
    --header 'Authorization=Bearer ${MCP_GITHUB_TOKEN}' \
    --confirm 'delete_*' --confirm 'merge_*' --safe 'get_*' --safe 'list_*' --safe 'search_*' \
    --description 'GitHub issues and pull requests'
```

This connects to the server, lists its tools, and writes two files under
`$AGENTS_PATH/_mcp/` (beside `_extensions`, and `_skills` when the library lives there):

```yaml
# _mcp/github.yaml
url: https://mcp.github.example/mcp
headers:
  Authorization: Bearer ${MCP_GITHUB_TOKEN}
trust: untrusted
confirm: [delete_*, merge_*]
safe: [get_*, list_*, search_*]
description: GitHub issues and pull requests
timeout: 60        # seconds one call may take; 60 when omitted
# allow: [issues_*, search_*]   # the only tools of the server the engine takes; all when omitted
# list_as: person               # a server that lists its tools to a person, by their token (below)
# relist_after: [enable_*]      # its tools whose call changes what the person is listed (below)
```

and `_mcp/github.lock.json` — the snapshot: every tool's name, title,
description, input schema and annotations, with a digest over them and when
they were taken. Both files belong in the agents repository; the secret does
not — `${MCP_GITHUB_TOKEN}` is read when the server is connected from the
engine's process environment or, failing that, from `conf/.env`, the two
places every secret setting is read from. Only the `MCP_` family may be named:
a file in the agents directory is not the way the engine's other secrets
travel to an address of the file's choosing (and the family never reaches an
agent's process).

A server on stdio is a command instead of a URL:

```
impi mcp add stands --command 'uvx jira-stands-mcp' --env 'STANDS_TOKEN=${MCP_STANDS_TOKEN}'
```

The engine starts it as a child of its own — one process per server, shared by
every agent, given `PATH` and the variables the entry names and nothing else of
the engine's environment. A child that dies fails the call in flight as
unreachable; the next call opens a new one. Its runtime (`uvx`,
`npx`, a binary) has to be in the engine's image or on the host the engine
runs on.

`allow` narrows a server to the tools whose names match one of its patterns
(the server's own names, `*` for any run of characters): a tool it does not
match is not the engine's — not advertised, not callable, not kept for
review — whatever the snapshot holds and whoever lists it. For a server that
offers far more than the deployment wants. It narrows what agents get, not
what is checked: the snapshot still holds, `impi mcp show` still prints, and
the check of a server the engine lists itself still compares everything the
server lists — a change outside `allow` withdraws an untrusted server like
any other. (What a `list_as: person` server lists a person is narrowed
before it is compared.)

`impi mcp list` shows every server, its trust and how many tools are pinned;
`impi mcp show <name>` the tools; `impi mcp refresh <name>` connects again and
pins the tools as they are now (with `--as <user id>`, and `--add`, for a
`list_as: person` server, below); `impi mcp remove <name>` forgets
the server.
A snapshot is read at `impi reload` — a tool it gained included, and the
first snapshot of a server the engine already knows; a new or removed server
and a changed entry (`trust`, `confirm`, `safe`, `allow`, `timeout`,
`list_as`, `relist_after`) need an engine restart (the servers are read at
start).

## Give an agent the tools

```yaml
runtime:
  tools:
    - read
    - mcp__github__*             # every pinned tool of the server
    - mcp__stands__list_stands   # or one at a time
```

`mcp__<server>__*` is the one pattern `runtime.tools` accepts: it stands for
the server's pinned tools, which the operator looked at when they declared it.
Everything else in the list is named one by one as before.

## Trust

Every server has a trust level, `untrusted` unless `--trusted` was given:

- **untrusted** — the snapshot is the truth. The engine connects, lists the
  tools and compares the digest — at start and again in the life of the
  process (below); a server whose tools differ has **all of them withdrawn**
  from every agent (the log says so, with `ERROR`), until someone reviews the
  change, runs `impi mcp refresh` and then `impi reload`, which hands them
  back. A server back to its snapshot on its own stays withdrawn: nobody
  looked. A server nobody pinned (`_mcp/<name>.yaml` without its lock)
  advertises nothing. (A `list_as: person` server is never withdrawn whole by
  what one person is listed: the tool that differs is shown to nobody, the
  rest stay — below.)
- **trusted** — the server's word is taken: a changed definition rewrites the
  snapshot and the tools follow it, at start and at every recheck (a
  `list_as: person` server: see below). For a server your own team runs.

The check runs again every `MCP_RECHECK_S` seconds (300; 0 for no timer), not
more often than a server's own `ttlMs` on its listing allows; at once when a
server on stdio sends `notifications/tools/list_changed`; and at `impi
reload`, which is the one check that reads the snapshots from disk again — the
operator's review. A server that could not be reached is said once in the log,
and once more when it is reached again.

A server that cannot be reached at start keeps its tools advertised, as any
service that is down would; each call answers with the error
(`<server>: unreachable: …`) and the model is told. The engine reconnects on
the next call — and sends the call again only when the request never left
(the connection was refused); a request that reached the server and got no
answer is not repeated, since the server may have run it, and the model is told
so (`did not answer in time; the call may have run — check before repeating
it`). A call that outlasts the server's `timeout` (60 s unless the entry says
otherwise — `impi mcp add --timeout 600` for a server that runs reports) is
that case.

## Confirmations

A tool is confirmed with the usual card — in every gateway the conversation is
live in, with "allow for…" windows and the ledger — unless somebody the engine
believes said it is harmless. Who may say so:

- the operator, in the server's entry: a tool matching `confirm:` (patterns
  with `*`) always asks, one matching `safe:` never does — except a tool that
  takes a person's file, which always asks (below); `confirm:` wins when both
  match;
- a **trusted** server, through its annotations, read with the protocol's own
  defaults: a tool is destructive unless it is marked `readOnlyHint: true` or
  `destructiveHint: false` — a server that says nothing about a tool has said
  "may destroy", not "harmless". The same reading is the tool's `destructive`
  flag ([creating-agents.md](creating-agents.md#tool-gating)), which an
  application's own rules may consult; an untrusted server's tools are all
  destructive by it;
- nobody else. An **untrusted** server's annotations are shown by `impi mcp
  show` but decide nothing — on a card every tool of such a server carries the
  warning mark: the protocol tells a client never to decide by hints from a
  server it does not trust. So every tool of an
  untrusted server asks until the operator names it in `safe:`.

The same reading decides what a program may call: a program (`run_python`) may call an MCP tool only when its server is `trusted`, marks it `readOnlyHint`, `confirm:` does not name it and it takes no person's file; `safe:` never makes a tool callable from a program, so no tool of an untrusted server is
([creating-agents.md](creating-agents.md) "Programs over many records").

`impi mcp add`, `show` and `refresh` say which tools are confirmed and how
many; a server whose reads all ask is one `--safe 'get_*'` (and a restart)
away — a tool that takes a file stays confirmed. The card shows the
tool's title, the server and the arguments: a short one as a fact on one line,
a long or multi-line one — a script, a comment's body — whole, as a passage,
so the person approves what they can read; a destructive tool gets the warning
mark. Where nothing can confirm (`INTEGRATIONS_ENABLED=false`) a confirmed
tool is not advertised at all — for an untrusted server that is everything
outside `safe:`, and for any server a tool that takes a file.

## Acting as the person

A header can be the token of the person whose turn it is, from their
[connected account](connections.md):

```
impi mcp add gitlab --url https://gitlab.example/mcp --header 'Authorization=${connection:gitlab}'
```

The header's value is exactly `${connection:<provider>}` and goes out as
`Bearer <token>`; the URL must be `https`. The tool then needs the connections
capability (it is advertised only where connections are configured) and works
only where the conversation is one person's own, as the connection tools do —
a direct message with them, or a channel, or a thread in one, kept per author
(`CHANNEL_CONVERSATION_PER_AUTHOR`), where the turn is the author's and its
cards are whispered to them; in a conversation several people share, whom the
tool would act as is not settled, and it refuses (`not_direct`). Such a tool
goes in `runtime.tools_in_channels` where the conversations are per author; the
person's token is fetched for each call and sent on a connection of that call
alone — the server's standing connection, the one that lists its tools, never
carries it — and a person who has not connected their account is told so by
the tool, in words the model repeats (how to connect, never a request for a
token). A `list_as: person` server is the exception the next section
describes: it is listed with a person's token, before their turn. A `401` on a call that carried the person's token ends their
connection, as it does for the connection tools: the engine forgets it and the
model asks them to connect again (a server whose own `${MCP_…}` credential
expired answers the same status, and from the status alone the two cannot be
told apart); a `403` is the server's refusal of a live token and changes nothing.
The model never sees the token.

### A server that lists its tools to a person

Some servers answer nothing without a person's token — not `tools/list`, not
`initialize` — and some give different people different tools: a gateway in
front of several backends lists a person the tools of the backends they have
switched on and may use. With the engine's own standing connection such a
server is unreachable for good; with one list for everybody the model is shown
tools the server would only refuse this person. Declare such a server
`list_as: person` — an `https` server with a `${connection:…}` header:

```
impi mcp add tracker --url https://mcp.tracker.example/mcp --header 'Authorization=${connection:tracker}' --list-as person
```

`add` writes the entry without connecting (there is nobody to connect as) and
says how to take the first snapshot; an entry written by hand does the same
with `list_as: person` in `_mcp/<name>.yaml`. Then:

- **Each person's conversation has the tools the server lists them.** Before
  a turn the engine asks the server for its tools with the token of the person
  whose turn it is (`initialize` and `tools/list` on a connection of their
  own, closed after), and the conversation keeps the tools that are **listed
  to them, pinned in the snapshot exactly as listed, and matched by `allow`**
  (a trusted server's: pinned by name — below).
  A listing is kept for five minutes (or the server's own `ttlMs`, when
  longer) per person — per connection of theirs, so a renewed token reads the
  same one and connecting again takes a new one. A turn waits for one at
  most 5 seconds: past that it goes on with the listing the person had, and
  the one being taken is kept when it lands. (Taking the person's token comes
  first and is not in the 5 seconds: it is the grant a call makes, and renews
  a token that has run out the way a call does.) The model is told of,
  and the engine's tool server serves, those tools and no other of the
  server's; a conversation whose set changed starts its runtime process again
  at that turn, as any change of a conversation's tools does.
- **Where there is nobody to list as, the conversation has none of the
  server's tools, and the model is told why** — one line in the turn's
  instructions, in the engine's words, so it says what to do rather than that
  the deployment cannot do it:

  | Case | What the model is told |
  |---|---|
  | the conversation is several people's (a channel, a thread — unless conversations are kept per author) | the tools work in a direct message |
  | the person has not connected the account the server acts at | to connect it, and how |
  | the server answered `401` to their token | the connection has ended; connect again (the engine forgets the connection, as a call's `401` does) |
  | the server did not answer in time, or failed | unavailable right now; ask again in a minute |
  | the server lists them none of its tools the deployment takes, or answers `403` to the listing | their account there has no access |
  | the server lists them tools, and none is pinned as listed | the tools wait for the operator's review; nothing the person can fix |

  A server that does not answer leaves a person **the listing they had**, when
  they had one; it is asked again after a minute, not at every turn. A turn
  that acts for nobody in a conversation that is one person's — a caller's
  asserted id, a task handed over without the person's accounts — has none of
  the tools and no line about it.
- **A tool nobody reviewed is shown to nobody.** A tool the server lists a
  person that the snapshot lacks, or holds with another definition, is not
  theirs: a definition the operator has not read does not reach the model.
  The rest of the server's tools stay — theirs and everybody's; one person's
  listing never withdraws the server. A tool whose name is anything but
  letters, digits, `_`, `.` and `-` (128 at most, a letter, digit or `_`
  first — what the protocol asks of a name, less a leading `-` or `.`) is
  not taken at all, and the log says so once. What happens to the
  new definition depends on trust:
  - **untrusted** — the log says so, once per definition (WARNING, `mcp
    <name>: lists a person <tool>, which is not pinned; it is shown to nobody
    until it is pinned as a person it is listed to` — or `…which is pinned
    with another definition…`), and it waits for the operator to pin it as
    somebody the server lists it to:

    ```
    impi mcp refresh <name> --as <user id> --add    # that person's listing joins the snapshot
    impi mcp show <name>                            # read what was pinned
    impi reload                                     # the engine takes the snapshot; the tools reach people
    ```

    With `--add` the person's listing **joins** the snapshot: a tool it
    lacks is added, one it holds with another definition takes the listed
    one, and the tools this person is not listed stay pinned — so a server
    that gives different people different tools is pinned a person at a
    time, by whoever has each part, and nobody needs access to all of it.
    The command prints what the listing brought. The log does not say who
    was listed the tool — ask the person who misses it. A tool the operator
    does not want stays unpinned, or out of the log with `allow:`. After 2000
    unreviewed definitions of one server the log says `no more are told of`
    until its next review (an `impi reload`), which also has whatever is
    still not pinned said again.
  - **trusted** — the server's word is taken: a person has the tools the
    snapshot holds **by name**, however this listing words them (a server may
    word a tool differently for different people). A new tool is pinned
    beside the ones the snapshot had (a person who sees fewer never shrinks
    it), joins the engine's tools without a restart, and people have it from
    their next listing; another wording of a pinned tool is pinned too, each
    wording once per engine process — the latest new one stands, for
    everybody: a server that words a tool for one person (their name, their
    project) has those words read in other people's conversations, so do not
    mark such a server trusted. A listing of nothing but new tools is, for
    the moment before they are pinned, told to the model as "unavailable
    right now".
- **A call may change the listing.** Name in `relist_after` the tools whose
  call switches something on or off at the server (`relist_after:
  [enable_backend, disable_*]`): after a successful call of one, the caller's
  listing is taken anew before their next turn. A call the server answers as
  a tool it does not know does the same. The tools of a conversation never
  change in the middle of a turn: what the call opened is there from the
  person's next message.
- **With several replicas** the listings kept, and what a call said of them,
  are each replica's own: a `relist_after` call on one replica leaves another
  replica's listing of the person standing until it goes stale (five
  minutes), and a tool a trusted server's listing pinned on one replica
  reaches the others when their own listing meets it, or at `impi reload`.
  The snapshot file is shared: a pin adds to the file as it is on disk.
- **It needs a snapshot to have tools.** Without one it advertises nothing,
  and the log says how to take one:

  ```
  impi mcp refresh <name> --as <user id>
  ```

  `--as` names whose connected account the snapshot is taken with — yours:
  connect your account in a direct message with the agent first. The id is the
  platform's user id; where more than one gateway has a connection at that
  provider for it, give the owner key as the connections keep it,
  `<gateway>:<user id>`. `refresh` without `--as` lists the owners connected
  there (keys only, no names). The command asks the server only for its tools
  — `initialize` and `tools/list`, never a call — over a connection with that
  person's token, renewed and written back the way a call renews it, and
  prints the audit line in its own output (`event=grant`, `via=command`, the
  server named in `purpose`). A `401` there is reported and forgets nothing.
  `refresh --as` pins that person's listing **as it is** — it replaces the
  snapshot, so take it as someone who sees everything the deployment should
  offer, or add the rest a person at a time with `--add`. What the command
  prints of a server — a tool's name, its description, the name of a file
  argument, an error's text — has control characters written out (`\x1b`,
  `\u202e`), never sent to your terminal. The engine takes the snapshot at
  `impi reload` (a server declared since the start needs the restart its entry
  does).
- **The timed check leaves it alone.** The check at start says so (`lists its
  tools to a person`) rather than calling the server unreachable; there is no
  standing connection to it.

An application with an entitlement source of its own gets these tools as the
ceiling it is handed — the exact names the person has, where they lack any of
the server's — and narrows further; see [building an app](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md).

## A person's file as an argument

A server that takes a document says so in its schema, the JSON Schema way:

```json
"document": {"type": "string", "contentEncoding": "base64", "contentMediaType": "application/pdf"}
```

That schema is in the pinned snapshot like the rest, so the operator saw it;
a top-level string argument counts (one nested in an object or an array is
passed as the model wrote it). The model cannot produce a file's content — it
has the path from the `[attached]` line, as it has for any file a person sends
— so the engine shows it the argument as that path, with the note "A file the
person attached in this conversation: give the path from its [attached] line;
the engine sends the file's content", and, when the call comes, puts the
content in its place: read once, checked against the engine's record of what
the conversation received (name, size, sha256 — kept under
`<attachments>/.received/`, outside every agent's tree, which no confinement
level hands an agent's process), checked against `contentMediaType` when the
schema names one, and sent as base64. The type check reads the bytes where
the engine can tell a type by them (PNG, JPEG, GIF, WebP, PDF); for any other
type the one the platform claimed for the file stands in. A path that is not a
file the person attached in this conversation is refused before any card is
drawn (`cannot run: …`); a file that is gone or was changed since it arrived,
or one of another type, is refused in the engine's words when the call comes,
and the model asks the person to attach it again. A file attached
before this record existed has no line in it and is refused the same way —
attach it again.

Such a call is **always confirmed**, whatever `safe:` or the server's hints
say: a person's file leaves the engine. The card names the argument, the
server, the file, the type the platform claimed, its size and digest — the
bytes sent are the ones the record describes. `impi mcp add`, `show` and
`refresh` mark the tool `takes a file`. Nothing to configure beyond attachments
and integrations being on (`ATTACHMENTS_ENABLED`, `INTEGRATIONS_ENABLED`).

A server on stdio runs beside the engine and may instead take the path as a
plain string and read the file itself, as a filesystem server does; what the
schema says is what the engine does. Sending a file by upload and id, for
sizes base64 does not suit, is not supported yet.

## What a result is

Whatever a server answers is a stranger's text: every MCP tool is
`returns_untrusted`, so its description carries the note and its result comes
wrapped (`{"untrusted": true, "note": …, "data": …}`). A text answer is handed
over as text, a `structuredContent` as JSON; a result the server marks
`isError` is handed over the same way, as `{"error": true, "text": …}` — the
server's words stay data. When the server could not be called at all, the tool
fails in the engine's own words (`<server> could not be reached; try again
later`) and the server's message goes to the log, not to the model.

## Protocol revisions

The engine speaks the current revision of the protocol, **2026-07-28**
(stateless: every request carries its version, the client's identity and its
capabilities in `_meta`, and on HTTP the `MCP-Protocol-Version`, `Mcp-Method`
and `Mcp-Name` headers), and falls back to the handshake era (**2025-11-25**,
`initialize` and a session) when a server turns out to be of it: on HTTP a
modern request answered with a 400, 404 or 405 that carries no modern error
(or a 400 asking for the session such a server keeps — `Server not
initialized`, `Mcp-Session-Id header is required`, `Missing session ID`, as
the official SDKs' servers with sessions answer), on stdio a
`server/discover` probe the server does not answer. A modern server that
names other supported versions (`-32022`) is spoken to in the newest one both
sides share; one that shares none is reported. A server that refuses the
version in words instead — a `400` with `-32600` or `-32000` saying the
protocol version is unsupported, as servers built on the official SDKs answer
— is read the same way: the newest version both sides share among those it
lists is agreed on, and with no list the engine falls back to the handshake.

## What is not supported

Only `tools/list` and `tools/call`. Resources, prompts, sampling (a server
asking the model to generate) and elicitation (a server asking the person a
question) are not offered to a server: a request a legacy server sends back is
answered "method not found", and a result that asks for more input
(`input_required`) is a tool error. OAuth sign-in at a server is not supported
either: authenticate with a header, from the engine's environment or from the
person's connection.

## Where the pieces are

`crucible.mcp`: `protocol` (the client, HTTP and stdio), `library` (the `_mcp`
directory), `snapshot` (the pinned definitions and their digest), `tools` (a
definition as a tool of the engine), `service` (the servers connected, checked
and called), `person_listings` (what a `list_as: person` server lists each
person, kept a while) and `entitlements` (`PersonListingEntitlements`, which
gives a conversation its person's tools). The composition root builds the registry from the snapshots
(`McpServers.registry_tools()`), starts the servers before the tool server,
rechecks them on a timer and at a reload (`McpServers.run`, `recheck`), and
applies what each check says: adds what was pinned since the start
(`ToolWiring.add_tools`), withdraws (`ToolWiring.withdraw`), hands back
what a review pinned again (`ToolWiring.restore`) and rewrites the manifests
when definitions moved (`ToolWiring.refresh_manifests`); see "Tools from MCP
servers" in [building-an-app.md](https://github.com/impi-lab/crucible/blob/main/docs/building-an-app.md).

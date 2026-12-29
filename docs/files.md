# Files and photos

Someone drops a screenshot into the chat and asks "what's wrong here?"; someone
forwards a PDF and asks for a summary. The engine downloads what was attached,
saves it where the agent can read it, and — for pictures — shows it to the model
directly.

## What the agent gets

Every attached file is downloaded before the turn starts and named in the
prompt, right under the message it came with:

```
[@alice · 2026-08-07 10:12 UTC]: what's wrong here?
[attached] screen.png — image/png, 214 KB — /app/data/attachments/assistant/dm1x…/f7k…-screen.png
```

The path is absolute and readable by the agent's own tools, so anything the
runtime can't look at directly is still fully available:

- **Pictures** additionally travel *into the model's view of the turn*, so the
  agent sees the image itself and can describe it. Give the agent no tools at
  all and this still works.
- **Everything else** — a PDF, a CSV, an archive — is a path. The agent needs
  `read` (text-ish files) and/or `bash` (everything else: `pdftotext`,
  `unzip`, a script of its own) in its `runtime.tools`, otherwise it can only
  see that a file arrived, not what is in it. A skill is the usual place to put
  a conversion recipe — see [skills.md](skills.md).

There is no automatic text extraction: what a PDF means depends on why you sent
it, and the agent is better placed to decide than a fixed pipeline.

## Where the files live

```
$DATA_DIR/attachments/<agent>/<conversation>/<file id>-<name>
```

In a containerized deployment `DATA_DIR` is `/app/data`, i.e. the `impi-data`
volume — attachments survive `impi update` and a rollback like the rest of the
engine's state. Per agent, per conversation: an agent can list what a thread has
accumulated, and no agent can reach another's files. `<conversation>` is the
conversation as the application keys it (`ConversationKey`) — the same key the
flow's record carries, so a tool's files directory is where the file is once
the flow keyed the conversation (a gateway that saved it under another key has
it moved there, below); with the default keying it is the platform's own id.

A conversation's files live as long as the conversation. `ATTACHMENT_RETENTION_DAYS`
(default 14; `0` keeps them forever) counts from the conversation's last
activity, not from each file's age: a file sent two weeks ago to a conversation
still going is where the prompt said it was, and a conversation nobody has
touched for that long loses its directory — the files people sent, the files
the agent wrote there, and the record of what arrived — in one motion. The same
happens at once when the conversation is forgotten by age (`SESSION_RETENTION_DAYS`)
or by hand (`impi sessions delete`, `purge-idle`). A directory the engine has no
conversation for goes once nothing has written to it for the retention. The
sweep runs at startup and hourly.

A conversation also holds at most `ATTACHMENT_CONVERSATION_MAX_MB` (200; `0`
no cap), the agent's own files in its directory counted: past it the oldest
files there make room for the one just received — never that one — and a tool
that is handed one of them afterwards is told it is no longer here. A message
redelivered by the platform — a reconnect, a retry — writes the same path again
rather than a second copy, because the platform's own file id names the file.

## Directories agents share

Beside its own files, an agent may have directories it shares with other
agents — `runtime.shared_dirs` in `agent.yaml`, one directory per name under
`SHARED_DIRS_ROOT`, writable to every confined agent naming it and told to
each process as `AGENT_SHARED_DIR__<NAME>` (an agent at `off` is told nothing). The place for what two agents work on
together — a checkout one edits and the other reviews — and not kept per
conversation or swept by the retention: it lives as long as the operator
keeps it. See [creating-agents.md](creating-agents.md#directories-agents-share).

## Sending a file to the user

The **`send_file`** tool posts a file into the conversation the turn is running
in — the same thread, not a new message somewhere else:

```
send_file(path="$AGENT_FILES_DIR/revenue.png", caption="Q3, by region")
```

Add it to the agent's `runtime.tools` like any other tool. It takes an absolute
path and an optional caption, and the agent typically writes the file first
(`bash`, `write`, a skill's script) and then sends it.

**Where it may read from.** These roots, checked after resolving the path so a
symlink can't lead out of them:

- the agent's **profile directory** — its own working directory;
- its **own directory**, named in its environment as `AGENT_FILES_DIR` — the
  attachment directory it was sent things in, and where it should write anything
  it means to send back. At the default [confinement](configuration.md) level,
  `conversation`, that is the conversation's own directory, and the only one of
  the agent's attachment directories the process can reach. Whatever the level,
  a call sends only from **its own conversation's** directory, or from
  directly in the agent's attachment directory — its `AGENT_FILES_DIR` at the
  `agent` and `off` levels — not from a folder under it, which is a
  conversation's: one agent talks to many people, and a path into another
  conversation's directory is refused ("a file of another conversation's");
- the **folder the turn works in**, when the client named one (`cwd` on
  [http](https://github.com/impi-lab/crucible/blob/main/docs/http-gateway.md) or [ws](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md)) — for that turn only.

Not the system temp directory: every process on the machine shares it, so a
path into it could send what another conversation, or the engine, left there.
An agent that wrote a file to `/tmp` to send it writes it to
`$AGENT_FILES_DIR` instead.

Anything else is refused with a message the agent can act on ("outside the
directories you may send from"), as are a missing file and one over
`ATTACHMENT_MAX_MB`. The engine's own configuration and checkout are outside
those roots, so "send me your .env" doesn't work.

`AGENT_FILES_DIR` is the path to prefer in a skill: it is the one root that
means the same thing wherever the agent's runtime runs.

## Per platform

| | Mattermost | Slack | ws | http |
|---|---|---|---|---|
| Incoming files | native | needs the `files:read` scope | inline in the frame | inline in the request body |
| Message with no text | delivered (a photo alone is a message) | same | same | same |
| `send_file` | uploads, then one post | `files.upload` (needs `files:write`) | a `file` frame | a `file` event in the turn's journal |

**Slack** attaches files to a `file_share` message; the bot downloads them with
its own token, which requires the **`files:read`** scope on the app (add it in
*OAuth & Permissions* and reinstall the app — without it Slack answers the
download with its sign-in page, and the engine logs exactly that). Sending needs
**`files:write`**.

**ws** services send bytes inline, base64-encoded, since a service may share no
filesystem with the engine:

```jsonc
{"type": "message", "agent": "helper", "conversation_id": "user-42",
 "text": "",                                    // a caption is optional here
 "files": [{"name": "photo.jpg", "mime": "image/jpeg", "data": "<base64>"}]}
```

and receive them the same way, one frame per file:

```jsonc
{"type": "file", "agent": "helper", "conversation_id": "user-42",
 "name": "chart.png", "mime": "image/png", "data": "<base64>", "text": "caption"}
```

See [ws-gateway.md](https://github.com/impi-lab/crucible/blob/main/docs/ws-gateway.md) for the rest of the protocol.

## Limits

| Knob | Default | What it does |
|---|---|---|
| `ATTACHMENTS_ENABLED` | `true` | off = attachments are ignored entirely |
| `ATTACHMENT_MAX_MB` | `20` | per file, both directions; a bigger incoming one is skipped (logged), the message still arrives |
| `ATTACHMENT_CONVERSATION_MAX_MB` | `200` | what one conversation holds in all, the agent's files counted; the oldest go first; `0` = no cap; not below `ATTACHMENT_MAX_MB` |
| `ATTACHMENT_RETENTION_DAYS` | `14` | days since the conversation's last activity after which its files go, record and all; `0` = keep forever |
| `INLINE_IMAGE_MAX_MB` | `4` | above this a picture is not shown to the model, only named by path |
| `INLINE_IMAGE_MAX_MEGAPIXELS` | `40` | what a shown picture may unpack to, read from its header (PNG, JPEG, GIF, WebP) without decoding it; above it, or when the header does not say, the picture is held back and its `[attached]` line says why, telling the model not to open it as an image. Only the pictures that would be shown are measured: one past the turn's count or over `INLINE_IMAGE_MAX_MB` is named by path and not measured |
| `ATTACHMENTS_DIR` | `{DATA_DIR}/attachments` | where they land |

At most 4 pictures per turn are shown inline; the rest are named by path.
The inline cap is deliberately below the per-file cap: model backends reject
large images, and a 12-megapixel phone photo is well past what any of them will
take.

A file is only shown to the model if its **bytes** really are a PNG, JPEG, GIF or
WebP — a `.png` that is something else (a corrupt download, a renamed file, an
iPhone HEIC) is passed by path instead. That check matters more than it looks:
the runtime session replays its history on every later turn, so a picture the
backend refuses would keep failing the conversation, not just the turn it
arrived in. If a backend ever refuses one anyway, the engine logs the failure
along with the command that resets that conversation — see
[troubleshooting.md](troubleshooting.md).

`send_file` sends one file per call, at most 5 in one message if a caller ever
batches them (Mattermost's own per-post limit).

A failure with one file never costs the user their message — the download error
is logged and the turn runs with whatever else arrived.

A gateway saves under the conversation's key as far as it can compute it
(`GatewayFactory(keying=…)`); when the application's key needs what only its
own sink learns later, the gateway's key is the platform's id, and the flow —
which settles the key when it opens the conversation's record — takes the file
into that conversation (`AgentFlow(file_keeper=store)`, `FileKeeper.adopt`),
record and all, before the model sees the path.

Under `<attachments>/.received/<agent>/<conversation>.jsonl` the engine keeps
a record of what arrived (name, size, sha256) — outside every agent's tree,
which no confinement level (`conversation`, `agent`) hands an agent's process;
with confinement `off` nothing is kept from a process, the known limit. A tool
that hands a person's file on (an MCP tool whose argument the server declares
as content, see [mcp.md](mcp.md)) asks that record, and gets the bytes only
while the file is the one that arrived; the flow asks it too, once per turn,
so a call on the file is captioned by the name the person gave it
([tool-trace.md](https://github.com/impi-lab/crucible/blob/main/docs/tool-trace.md)).

Beside it, `<attachments>/.stash/<agent>/<conversation>/` is the
conversation's stash: a value too long to hand the model whole — a
`run_python` program's result — kept by id for a later program to take back
([creating-agents.md](creating-agents.md) "Programs over many records"), with
whether it holds other people's text. Out of the agent's tree for the same
reason; the newest 20 entries are kept, one entry at most
`ATTACHMENT_MAX_MB`, and the stash goes when the conversation is forgotten.
With attachments off there is none: a long result is only cut.

# The ws gateway (custom client services)

The `ws` gateway lets **your own program** talk to agents without Slack or
Mattermost: the service dials the engine's WebSocket hub, authenticates with
its service token, and exchanges JSON frames over one duplex socket. Typical
shape: a bridge that watches some other chat under your personal account and
forwards each correspondent's messages to an agent that answers on your
behalf — every correspondent in their own, strictly isolated conversation.

The mental model mirrors Mattermost: a **service** is like your user account
(one connection, one token), **agents** are like bots — the service picks the
addressee per message, and every agent keeps its own profile/personality.

## Wiring

1. Put an agent on the ws gateway: `AGENTS_GATEWAY__<AGENT>=ws` (or
   `impi agent add --gateway ws`). No per-agent token — access is authorized
   per service.
2. Register a service: `impi ws add-service my-bridge [--agents a,b]` — or by
   hand:
   ```
   WS_SERVICE_TOKEN__MY_BRIDGE=<secret>
   WS_SERVICE_AGENTS__MY_BRIDGE=helper,scribe   # optional; unset = all ws agents
   WS_SERVICE_DELTAS__MY_BRIDGE=text            # optional; text, thoughts — unset = none (protocol 2)
   WS_SERVICE_TOOL_OUTPUT__MY_BRIDGE=true       # optional; what built-in tools did — unset = no (protocol 2)
   WS_SERVICE_ROOTS__MY_BRIDGE=/srv/projects    # optional; folders a message may name as `cwd`
   ```
3. Restart the engine. The hub starts only when some agent runs on `ws`,
   listening on `WS_HOST:WS_PORT` (default `0.0.0.0:8424`).

`WS_SERVICE_DELTAS__<NAME>` says which deltas the service may be granted when
its hello asks ([protocol 2](#protocol-2-following-turns-whole)): `text`, the
answer as the model writes it, and `thoughts`, the model's reasoning. Unset
or empty grants none; any other word stops the engine at start, once the hub
is built — some agent runs on `ws`
(`WS_SERVICE_DELTAS__MY_BRIDGE: <word> is not one of text, thoughts`).
`WS_SERVICE_TOOL_OUTPUT__<NAME>=true` lets the service be granted
`tool_output` ([below](#protocol-2-following-turns-whole)): what the
runtime's built-in tools did — the one result that leaves a turn, so it is
off unless set. A value that is not a boolean stops the engine at start the
same way (`WS_SERVICE_TOOL_OUTPUT__MY_BRIDGE: 'v' is not a boolean
(true/false)`).
`WS_SERVICE_ROOTS__<NAME>` lists the folders a message may name for the agent
to work in ([below](#the-folder-the-agent-works-in)): absolute paths separated
by the system's path separator (`:`; `;` on Windows). Unset, the service may
name none; a relative path stops the engine at start, once the hub is built
(`…: a root must be an absolute path`). Both are read only for a service that
has a token, and only when some agent runs on `ws`; so is the tool-output
setting.

The service connects OUT to the engine, so it needs no inbound port of its
own — it works from behind NAT, from a laptop, from anywhere that can reach
the engine.

## Protocol

Connect: `GET ws://<engine>:8424/ws` with header
`Authorization: Bearer <service token>`. Bad token → HTTP 401. One active
connection per service — a reconnect supersedes the previous socket.

All frames are JSON text messages. Two protocols share the socket: a
connection whose first frame is not `hello` speaks **protocol 1**, described
first — a reply per turn, nothing in between. One that opens with `hello`
may speak [protocol 2](#protocol-2-following-turns-whole) and follow its turns
whole: each turn's tool activity, its cards, the text as it is written. The
choice is made per connection: a service that spoke protocol 2 before and
reconnects without a `hello` speaks protocol 1.

**Service → engine:**

```jsonc
// deliver a message to an agent; conversation_id is YOUR key (e.g. the
// correspondent's id) — distinct ids never share agent memory
{"type": "message", "agent": "helper", "conversation_id": "user-42",
 "text": "hello",
 "user_id": "u42",        // optional
 "username": "alice",     // optional
 "message_id": "m-1",     // optional; supply stable ids to dedupe redeliveries
 "kind": "dm",            // optional: dm (default) | thread | channel
 "cwd": "/srv/projects/site",  // optional: the folder the agent works in, within the service's roots
 // optional attachments, bytes inline (your service may share no filesystem
 // with the engine). With files, "text" may be empty — a photo is a message.
 "files": [{"name": "photo.jpg", "mime": "image/jpeg", "data": "<base64>"}]}

// discovery: which agents can this service address?
{"type": "agents"}

// stop the turn running in a conversation (the turn posts what it had, then a
// "stopped" notice; the next turn is told it did not finish)
{"type": "cancel", "agent": "helper", "conversation_id": "user-42"}
```

**Engine → service:**

```jsonc
{"type": "reply",  "agent": "helper", "conversation_id": "user-42", "text": "…"}
{"type": "notice", "agent": "helper", "conversation_id": "user-42", "text": "…",
 "code": "timeout"}                 // status/fallback; `code` names the kind when there is one
{"type": "agents", "agents": [{"name": "helper", "role": "…", "description": "…"}]}
{"type": "cancelled", "agent": "helper", "conversation_id": "user-42",
 "cancelled": true}                 // false: nothing was running there
{"type": "error",  "detail": "…"}   // bad frame / unknown agent / an agent that cannot be stopped; the socket stays open
{"type": "error",  "detail": "…", "code": "cwd_refused"}   // a refused folder: cwd_not_allowed | cwd_refused | validation

// a file the agent sent (one frame per file; the caption rides with the first)
{"type": "file", "agent": "helper", "conversation_id": "user-42",
 "name": "chart.png", "mime": "image/png", "data": "<base64>", "text": "caption"}
```

Replies arrive whenever the agent's turn finishes (seconds to minutes) — the
`message` frame is fire-and-forget, correlate by `conversation_id`. Text is
Markdown as-is — a table or a chart block (markvis 2, [creating-agents.md](../../../docs/creating-agents.md)
"Tables and charts") included; rendering is the service's business.

A `notice` is the engine speaking, not the agent — a turn that failed or
produced nothing. Its `text` is a sentence for a person; its `code`, when
present, is for a program: `timeout`, `busy`, `quota`, `credentials`, `context`,
`model_unavailable`, `model_not_allowed` (the application entitled the conversation to a model the agent's profile does not list; nothing ran), `runtime_unavailable`, `agent_error`, `empty_answer`, `over_budget` (the turn spent more than its token budget and was stopped; what it did stands), `budget_spent` (the agent's or this person's budget for the day is spent: nothing ran, again after 00:00 UTC), `stalled` (the model
stopped responding mid-turn), `truncated` (the answer hit the model's length limit), `stopped` (a person ended the turn — a `cancel` frame, a `/stop` in chat; not a failure), `not_admitted` (the application did not let the turn run — a sign-in is wanted; the frame then may carry `link`, a URL for this service's person alone, and `label`, the word for its button). Show
the text, or word the code yourself; ignore codes you do not know. A notice
for one person alone — a sign-in link, an answer the application held back
from the others and gave to the one who asked — carries `for_user_id`, the
`user_id` of that person: in a conversation of several people (`kind: thread`
or `channel`), show it to them only.

### The folder the agent works in

A program beside the engine on one machine — a desktop client with the
person's projects in folders — may name the folder a conversation's agent
works in: `cwd` in the `message` frame, in either protocol. The agent's
process then runs there instead of in its profile directory, and its
built-ins (`read`, `edit`, `bash`, …) work relative to it (on `antigravity` the
process stays in a directory of the engine's, the agent is told the folder in
its prompt, and its file tools take absolute paths); a confined process
may write there. What the folder's `AGENTS.md` and `CLAUDE.md` say reaches the
agent only with `runtime.project_instructions` on
([creating-agents.md](../../../docs/creating-agents.md#what-a-project-says-runtimeproject_instructions)).
**On `pi` a folder can run code of its own**: the process starts in it trusting
its files, so an extension in the folder's `.pi/extensions/`, or one its
`.pi/settings.json` names, runs with the agent's rights, nobody asked. Give a
service whose agents run on `pi` roots only over folders you trust
([security.md](../../../docs/security.md#known-limits)). The operator decides which folders a service may name,
with `WS_SERVICE_ROOTS__<NAME>`:

- a service with no roots names none — `error` with code `cwd_not_allowed`;
- a folder that is not an absolute path, does not exist, is not a directory,
  or is outside every root once its links are resolved (a link cannot lead
  out of them) — `cwd_refused`;
- a `cwd` that is not a non-empty string — `validation`.

A refused message is not delivered. A later message without `cwd` keeps the
conversation's last folder (per agent and conversation), checked against the
roots again each time; the engine keeps it in memory, so a restart forgets it
and the agent is back in its profile directory until a message names one
again. A turn the engine starts itself (a scheduled task) works in the
profile directory.

## Protocol 2: following turns whole

A service that wants more than the reply — the tools a turn runs, its cards
to answer, the answer as the model writes it — opens the connection with
`hello`:

```jsonc
// service → engine, the first frame
{"type": "hello", "protocol": 2, "features": ["turns", "deltas.text", "deltas.thoughts", "tool_output"]}

// engine → service: what was granted, and the agents this service may address
{"type": "hello", "protocol": 2, "features": ["turns", "deltas.text"],
 "agents": [{"name": "helper", "role": "…", "description": "…"}]}
```

| feature | what it gives |
|---|---|
| `turns` | each conversation as a journal of `event` frames; `subscribe` to catch up; `action` to answer a card |
| `deltas.text` | the answer as the model writes it, as `delta` frames (kind `text`) |
| `deltas.thoughts` | the model's reasoning as it thinks (kind `thought`) |
| `tool_output` | what the runtime's built-in tools did, as `tool_output` frames |

An application that judges answers before they are posted
([building-an-app.md](building-an-app.md), `AnswerJudge`) sends no text or
reasoning deltas at all: the answer arrives whole, as an event, once judged —
the application's text instead, when it held the answer back. `impi` judges
none.

A delta is granted only beside `turns`, and only as far as
`WS_SERVICE_DELTAS__<NAME>` allows the service; `tool_output` only beside
`turns` and only with `WS_SERVICE_TOOL_OUTPUT__<NAME>=true`; a feature the engine does
not know is ignored, not refused. Another `protocol` number, or `features`
that are not a list of strings, is answered `{"type": "error", "code":
"protocol", "detail": "…"}`. A hello without `turns` changes nothing from
protocol 1. The log says `ws service <name>: protocol 2, features <list>`
(`none` when nothing was granted).

**Events.** With `turns`, everything the agent says in a conversation is an
event of that conversation's journal, in the vocabulary of the
[http gateway's journal](http-gateway.md#events) — the same types, the same
payloads:

```jsonc
{"type": "event", "agent": "helper", "conversation_id": "user-42", "turn_id": "…", "seq": 7,
 "event": {"seq": 7, "at": "2026-12-19T10:00:00+00:00", "type": "tool.started",
           "callId": "…", "tool": "read", "caption": "Reading notes.md",
           "kind": "read", "title": "", "locations": ["notes.md"]}}
```

`seq` grows across turns, per conversation — the service's conversation id,
whichever of its agents speaks there — so one number is all a service keeps
to catch up. `turn_id` names the turn the event belongs to, `""` for one said
outside a turn. A turn opens with `turn.started` (`startedBy`: `caller`, or
`engine` for a turn the engine started itself) and ends with `turn.finished`
(`outcome`, `durationS`, `calls`, `failedCalls`; there is no `traceToken`
here, and no `next`); between them come `tool.started` (with `kind`,
`title` and `locations` — what kind of call a built-in made, the runtime's
own line for it and the files it names; empty for the engine's own tools),
`tool.finished`, `tool.awaiting`, `progress`, `plan` (the model's plan, whole,
where the runtime keeps one), `message` (the reply), `notice` (with its
`code`, and `link`/`label` when it carries them), `file`, the cards, and —
for an agent with `runtime.session_control` on — `session_modes` and
`runtime_commands` (below).
`message.joined` and `message.read` are http's alone. A reply, a notice and
a file are events for such a service, never protocol-1 frames.

**Deltas.** With a delta granted, the text arrives as it is written:

```jsonc
{"type": "delta", "agent": "helper", "conversation_id": "user-42", "turn_id": "…",
 "message_id": "…", "kind": "text", "text": "Found the"}
```

`message_id` is new for each stretch the model writes between its tool
calls; the pieces of one stretch, joined, are what it wrote. The finished
text still comes as the `progress` or `message` event — draw the deltas
while they come, and take the event as the text. A delta has no `seq`, is
never journaled or replayed, and is dropped while the service is not
connected. Thoughts come only from a model that shows its reasoning (Codex
on a ChatGPT account may send none), and go nowhere but this frame: not into
a journal, a chat, a trace, the telemetry or the conversation's history.

**Tool output.** With `tool_output` granted, what a built-in tool of the
runtime's did arrives as it happens:

```jsonc
{"type": "tool_output", "agent": "helper", "conversation_id": "user-42", "turn_id": "…",
 "call_id": "…", "tool": "bash", "form": "terminal", "text": "3 files changed\n"}
{"type": "tool_output", "agent": "helper", "conversation_id": "user-42", "turn_id": "…",
 "call_id": "…", "tool": "edit", "form": "diff",
 "path": "notes.md", "old": "draft", "new": "final"}
```

`form` is `text` (what the tool returned), `terminal` (what a command
printed) or `diff` (a change to `path`: `old` replaced by `new`; `old` is
`null` when the file was written whole). `call_id` is the `callId` of the
call's `tool.started`; a call may send several frames. Each text — `text`,
`old`, `new` — is cut at 100 000 characters, and the frame then says `"cut":
true`. Only the runtime's built-ins send it (pi's, Claude Code's, Codex's
patch tool), never the engine's typed tools, whose results the engine keeps
to itself. Like a delta it has no `seq`, is never journaled or replayed, is
dropped while the service is away, and goes nowhere else — not a chat, the
trace or the telemetry. Codex may send a patch's change before a person was
asked about it (`runtime.confirm`); a patch then declined ends with
`tool.finished` `ok: false`.

**Catching up.** A service that reconnects says where it left off:

```jsonc
{"type": "subscribe", "conversation_id": "user-42", "after": 7}
// → the events with seq > 7, in order; first, when some are no longer kept:
{"type": "gap", "conversation_id": "user-42", "oldest": 12}
```

The journal keeps an event 600 seconds and at most 500 events per
conversation. `gap` names the oldest event still kept when `after` is older
than that, or beyond what the journal has reached — after an engine restart
the journal begins again and `seq` starts at 1. A `conversation_id` that is
not a non-empty string or an `after` that is not a non-negative integer is
an `error` with code `validation`. While the service is away its
conversations go on being journaled (its last hello's grant is kept), and
the 200-frame buffer of protocol 1 is not used.

**Cards.** A card is an event with live controls — `confirmation`
(the tool gate's request for a yes, as data — a typed tool's, or a runtime
built-in's the profile asks about, `runtime.confirm`), `actions` (a question the turn
waits on), `cards` (a screen; the same `postId` again redraws it), then
`confirmation.updated` and `actions.retired` once it is answered, withdrawn or
gone. The service answers a control with an `action` frame:

```jsonc
{"type": "action", "conversation_id": "user-42", "post_id": "…", "action_id": "yes", "answers": {"profile": "payments-ro"},
 "value": "…",            // a menu's pick; a button answers with its own value
 "user_id": "u42", "username": "alice"}   // optional: who clicked
// → engine
{"type": "outcome", "conversation_id": "user-42", "post_id": "…", "outcome": "resolved"}
```

A confirmation card's event carries `inputs` — fields the application asks the
person to choose beside yes or no (`name`, `label`, `type` — `select`,
`radio`, `bool`, `text`, `textarea`, `number` — `optional`, `helpText`,
`options` with `value`, `label`, `group`, and `value`, where it starts) — and
`answers`, what each holds now, as strings (a `bool` `"true"` or `"false"`);
empty on most cards. `answers` in the `action` answers them by name (only the
ones changed are needed); an answer a field does not take, `answers` that is
not an object or `answers` on a control that is not a confirmation's is an
`error` frame `validation`, and nothing is decided. A `confirmation.updated`
with live controls and new `answers` is the card after a person changed its
fields elsewhere: keep it clickable.

`outcome` is `resolved`, `redrawn` (a screen; `private_note` beside it when
the screen tells the clicker something alone), `not_mine` (answered elsewhere
first), `unreachable` (the replica the question waits on did not answer
just now: the card stays live, try again) or `not_allowed` (this clicker may not answer it — a tool call's card
is answered by the person whose message started the turn, or by
`TOOL_APPROVERS`). A refusal is an `error` frame with a `code`: `not_found`
(no such control — answered, retired, its turn over), `not_available` (a
form, forms being chat-only; or interactivity off on the engine, when nothing
can answer a card), `validation` (a
value the menu does not offer, a missing field). A click the application's
admission refuses (`not_admitted` by default) is `{"type": "error", "code":
"not_admitted", "detail": "…", "conversation_id": "…", "post_id": "…"}` with
`link` and `label` when the rule gave somewhere to go; nothing was answered
and the card stays live. `subscribe`, `action` and `set_mode` without a
granted `turns` are answered with code `protocol`.

**Modes and commands.** For an agent whose profile says
`runtime.session_control: true` (a `claude`, `codex` or `antigravity` agent; off by
default), the journal carries the runtime's session modes and its own
commands, and the service may choose the mode. **A mode that does not ask
takes `runtime.confirm` and the engine's refusals away for that session — on
`codex` its allowlist of built-ins for writes as well** — read [what turning
it on costs](../../../docs/creating-agents.md#what-turning-it-on-costs) before offering it.

```jsonc
// events, journaled and replayed on subscribe like any other
{"type": "event", "agent": "helper", "conversation_id": "user-42", "turn_id": "…", "seq": 3,
 "event": {"seq": 3, "at": "…", "type": "session_modes", "current": "default",
           "available": [{"id": "default", "name": "…", "description": "…"},
                         {"id": "acceptEdits", "name": "…", "description": "…"}]}}
{"type": "event", "agent": "helper", "conversation_id": "user-42", "turn_id": "…", "seq": 4,
 "event": {"seq": 4, "at": "…", "type": "runtime_commands",
           "commands": [{"name": "review", "description": "…", "inputHint": "…"}]}}

// service → engine: put the conversation's session in another mode
{"type": "set_mode", "agent": "helper", "conversation_id": "user-42", "mode": "acceptEdits"}
// engine → service, and a `session_modes` event in the journal (turn_id: the
// turn running in the conversation, "" outside a turn)
{"type": "mode_set", "agent": "helper", "conversation_id": "user-42", "mode": "acceptEdits"}
```

`session_modes` and `runtime_commands` come at the first turn of a process
and whenever either changes; each replaces the one before. The names,
descriptions and the list are the runtime's own: the engine adds none and
filters none. A `message` whose text starts with `/`, alone in its turn, is
the runtime's command, run as written (`/review`); it is never put into a
running turn, and on the conversation's first turn (the first message, or
the first after the runtime lost its memory of it) it reaches the model as
text with the history replayed — send it again once the conversation is
under way.
The mode chosen is remembered for the conversation and put back in a later
process, until the conversation is reset. A refusal is an `error` frame with
a `code` (and `agent` and `conversation_id` for the first four):
`session_control_off` (the agent's
profile hands no mode to a client), `unknown_mode` (the runtime offers no
such mode in this session), `no_session` (no live session of the
conversation here: run a turn first — and the answer, too, when the
conversation's session is live on another replica), `mode_not_set` (the
runtime refused the change), `validation` (a missing field, an agent this
service may not address), `not_available` (an agent whose flow takes no
mode — none of impi's: their flow passes the word on, and an agent with the
setting off answers `session_control_off`). `set_mode` keys the
conversation as a direct one: with `CHANNEL_CONVERSATION_PER_AUTHOR` on, a
channel conversation of one author's is not the one it reaches, and the
answer is `no_session`.

Protocol 1 is unchanged by all this, but for three things: a `message` frame
may name its folder (`cwd`, [above](#the-folder-the-agent-works-in)), refused
with a `code`; an `error` frame answering a frame of protocol 2 carries a
`code`; and the log line for a card that degrades to text says the agent's
service speaks protocol 1.

**One writer, bounded.** Once a hello grants protocol 2, every frame the
connection gets — events, deltas, answers, refusals — is sent in the order it
was written. A service that reads too slowly is held to 1000 frames waiting:
past that, deltas and tool output are dropped (the log says `ws service
<name> reads too slowly: deltas and tool output are dropped while its outbox
is full (1000 frames)` once per connection, at info),
and an event that finds no room closes the connection with code 1013 (try
again later) — the event is in the journal, and the service catches up with
`subscribe` after reconnecting. An event is never dropped while the
connection carries on.

## Semantics worth knowing

- **Isolation.** Sessions key on `(agent, conversation_id)`; internally the
  key is namespaced with the service name, so even two services reusing the
  same conversation id at the same agent never share history. Replies are
  routed back to the owning service and the namespace is stripped. Any
  conversation id is fine — `john@x` and `john-x` are two conversations, not
  one: the runtime's session key keeps a digest of whatever it had to coerce.
- **Offline services.** On protocol 1, if the socket is down when a reply
  lands, it goes to a bounded per-service buffer (200 frames, in-memory) and
  is flushed on reconnect. An engine restart drops the buffer. On protocol 2
  the journal stands in for the buffer: `subscribe` after reconnecting.
- **Dedupe.** Redelivered frames with the same `message_id` are processed
  once (per agent). Without `message_id` every frame is a fresh message.
- **Time.** A message is stamped with the time the engine received it, and
  the model reads that time in the prompt — it is how the agent knows what
  "today" is.
- **Cards need protocol 2.** On protocol 1 a confirmation card or a
  question arrives as a plain-text `notice` that nobody can answer. On
  protocol 2 they are live (above). Either way, don't give ws agents the widgets they fire and
  forget (`ask_user_buttons`, `ask_user_select`) or `open_form`: on protocol 2
  a click on such a widget answers `not_found` — no turn waits on it — and a
  form `not_available`. Handing a task to another agent (`delegate`) is not
  offered on ws at all: which protocol a service speaks is known only once it
  connects, and a confirmed task could wait for a yes that cannot come.
- **No tool-trace widget, no trace record.** A ws turn draws no widget and
  writes no record to the tool trace; a protocol-2 service reads the steps
  from the turn's events.
- **Files.** Inline bytes are saved like any other attachment and named in the
  agent's prompt (pictures also go to the model directly) — see
  [files.md](../../../docs/files.md). A file past `ATTACHMENT_MAX_MB` is skipped; undecodable
  base64 answers with an `error` frame and the message is not delivered. In the
  other direction, `send_file` produces a `file` frame (a `file` event on
  protocol 2); on protocol 1, like replies, it is buffered while the service
  is offline, and on protocol 2 it is journaled like every event.

## A minimal client (Python + aiohttp)

```python
import asyncio, json, aiohttp

ENGINE = "ws://localhost:8424/ws"
TOKEN = "…"  # from `impi ws add-service`

async def main():
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(
            ENGINE, headers={"Authorization": f"Bearer {TOKEN}"}
        ) as ws:
            await ws.send_json({"type": "agents"})
            await ws.send_json({
                "type": "message", "agent": "helper",
                "conversation_id": "user-42", "text": "hello!",
            })
            async for msg in ws:
                frame = json.loads(msg.data)
                if frame["type"] == "reply":
                    print(f"[{frame['conversation_id']}] {frame['text']}")

asyncio.run(main())
```

Production clients add reconnect-with-backoff around `ws_connect` — buffered
frames arrive right after the handshake.

The same client on protocol 2 sends the `hello` first, keeps the last `seq`
it saw per conversation, and after a reconnect sends `subscribe` with it:

```python
            await ws.send_json({"type": "hello", "protocol": 2, "features": ["turns", "deltas.text"]})
            for conversation, seq in last_seq.items():
                await ws.send_json({"type": "subscribe", "conversation_id": conversation, "after": seq})
            async for msg in ws:
                frame = json.loads(msg.data)
                if frame["type"] == "delta":
                    print(frame["text"], end="", flush=True)
                elif frame["type"] == "event":
                    last_seq[frame["conversation_id"]] = frame["seq"]
                    if frame["event"]["type"] == "message":
                        print(f"\n[{frame['conversation_id']}] {frame['event']['text']}")
```

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The vocabulary the pi driver speaks to a runtime host that runs elsewhere:
the pieces of a pi command line, as keys, and the lines pi then exchanges.

One WebSocket per session. Control travels as TEXT frames — JSON objects with a
``type`` — and the line-delimited byte stream travels as BINARY frames, one line
per frame. Keeping the two apart is what stops every runtime line from being
JSON-encoded inside another JSON object: a single tool result can be megabytes,
and paying to escape it twice would be paying for nothing.

The order is fixed: the client sends ``spawn`` first and waits for ``ready``
before writing any line. After that either side may send lines until the host
sends ``exit`` (the process ended, with the detail that says why) or the socket
closes.

Beside the sessions, plain HTTP past the same token: the conversations whose
memory the host keeps (``GET MEMORY_PATH``), and one of them forgotten
(``DELETE MEMORY_PATH/<session_id>``) — the engine holds the inventory, the
host the memory, so a conversation deleted, reset or idle past the retention
is forgotten on the host's side too.

The host declares this same vocabulary in its own package instead of importing
it from here. It ships inside the agent's image, and making it depend on this
library would put the engine's whole dependency set back into that image — which
is the thing a separate image exists to avoid. A contract test holds the two
copies to each other, so the duplication cannot drift silently.

This module is constants only. That is what makes that test possible.
"""

from crucible.ports.agent.spec import SYSTEM_PROMPT_MODES, THINKING_LEVELS

# Bumped when a field changes meaning or becomes required — or when the command
# line a host spells for the same frame changes (3: the personality by
# --system-prompt and --no-context-files; 4: the personality appended instead
# when the frame says so, and a conversation's memory read and forgotten
# through the host). A host that answers with a different number is
# refused rather than half-driven: a spawn that quietly loses its tool
# allowlist, or its personality, is worse than one that does not happen.
PROTOCOL_VERSION = 4

# Endpoints.
SESSION_PATH = "/session"
HEALTH_PATH = "/health"
MEMORY_PATH = "/memory"

# The shared secret, per agent. The host is reachable only from the engine's
# side of a private network, but the agent's own shell is on that network too —
# and without a token it could ask its host for a process with an allowlist
# nobody granted it.
TOKEN_HEADER = "X-Runtime-Token"

# Control frame types.
MSG_SPAWN = "spawn"
MSG_READY = "ready"
MSG_ERROR = "error"
MSG_EXIT = "exit"

# Control frame keys.
KEY_TYPE = "type"
KEY_VERSION = "v"
KEY_AGENT = "agent"
KEY_SESSION_ID = "session_id"
KEY_TOOLS = "tools"
KEY_SKILLS = "skills"
KEY_PROVIDER = "provider"
KEY_MODEL = "model"
KEY_THINKING = "thinking"  # the runtime's thinking level; "" or absent = its default
# The levels a spawn may name — the port's scale; the relay keeps a copy the
# tests compare with this one.
THINKING_LEVELS = THINKING_LEVELS
# How the personality is handed over: one of the port's SYSTEM_PROMPT_MODES;
# absent = in place of the runtime's own prompt.
KEY_SYSTEM_PROMPT_MODE = "system_prompt"
SYSTEM_PROMPT_MODES = SYSTEM_PROMPT_MODES
KEY_SYSTEM_SUFFIX = "append_system_prompt"
KEY_ENV = "env"
KEY_ENV_FILES = "env_files"
KEY_MESSAGE = "message"
KEY_DETAIL = "detail"
# The memory answers: the session ids remembered, and how many files went.
KEY_SESSIONS = "sessions"
KEY_REMOVED = "removed"

# A skill reference on the wire: which mounted root it lives under, and where
# beneath it. Never an absolute path — the two sides do not share a filesystem,
# and a path that happens to exist on both would be the worst outcome of all.
KEY_ROOT = "root"
KEY_PATH = "path"
ROOT_PROFILE = "profile"
ROOT_LIBRARY = "library"
ROOT_FILES = "files"
# A directory agents share, under the host's shared root: writable, and
# named to the process by the variable the reference carries.
ROOT_SHARED = "shared"

# Confinement on the wire: present = start the process confined. What it may
# write beyond its own memory and scratch space, as references against the
# agent's files directory, each optionally naming the variable that points the
# process at it; and the TCP ports it may connect to (absent or empty = the
# network is not restricted), to which the host adds the ports of the services
# it reaches for the engine. The host builds the rest of the rules from its
# own mounts.
KEY_CONFINEMENT = "confinement"
KEY_WRITABLE = "writable"
KEY_VARIABLE = "variable"
KEY_PORTS = "ports"

# One event can be a large tool result; the local transport gives the reader the
# same room, and a mismatch here would surface as a dead socket mid-answer.
MAX_FRAME_BYTES = 16 * 1024 * 1024

# Close codes, in the private range. Distinct because they mean different things
# to an operator: a wrong token is a deployment mistake, a version mismatch is a
# half-finished update, a protocol violation is a bug.
CLOSE_UNAUTHORIZED = 4401
CLOSE_PROTOCOL = 4400
CLOSE_VERSION = 4426

"""The vocabulary this host speaks to the engine that drives it.

One WebSocket per session. Control travels as TEXT frames — JSON objects with a
``type`` — and the line-delimited byte stream travels as BINARY frames, one line
per frame. Keeping the two apart is what stops every runtime line from being
JSON-encoded inside another JSON object: a single tool result can be megabytes,
and paying to escape it twice would be paying for nothing.

The order is fixed: the client sends ``spawn`` first and waits for ``ready``
before writing any line. After that either side may send lines until this host
sends ``exit`` (the process ended, with the detail that says why) or the socket
closes.

Beside the sessions, plain HTTP past the same token: the conversations whose
memory the host keeps (``GET MEMORY_PATH``), and one of them forgotten
(``DELETE MEMORY_PATH/<session_id>``) — the engine holds the inventory, the
host the memory, so a conversation deleted, reset or idle past the retention
is forgotten on the host's side too.

This is a copy. The engine's driver declares the same constants, and this
package deliberately does not import them: it ships inside the agent's image,
and depending on the engine's library would put the engine's whole dependency
set back into that image — which is what a separate image exists to avoid. A
contract test in the workspace holds the two copies to each other, so the
duplication cannot drift silently.

This module is constants only. That is what makes that test possible.
"""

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
# The levels a spawn may name; a copy of the engine's, compared by its tests.
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# How the personality is handed over; a copy of the engine's words, compared
# by its tests. Absent = in place of the runtime's own prompt.
KEY_SYSTEM_PROMPT_MODE = "system_prompt"
SYSTEM_PROMPT_MODES = ("override", "append")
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

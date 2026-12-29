# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pi driver: spawns and drives `pi --mode rpc` over line-delimited JSONL.

Layers (each testable in isolation): protocol (pure encode/decode) -> transport
(the bytes) -> session (one turn at a time) -> runtime (what a pi process is
started with, over the shared session pool of ``runtimes.common``). Crossing
those, ``hosts/`` decides WHERE the process runs: as a child of this one, or in
a container of the agent's own.
"""

from pathlib import Path

from crucible.runtimes.common.memory import safe_session_id
from crucible.runtimes.pi.errors import (
    PiError,
    PiHostError,
    PiProcessError,
    PiProtocolError,
    PiTimeout,
)
from crucible.runtimes.pi.hosts import (
    HostRouter,
    LocalHost,
    RemoteHost,
    RuntimeHost,
)
from crucible.runtimes.pi.profiles import (
    PiProfile,
    build_pi_profile,
    narrow_pi_profile,
    with_tool_env,
)
from crucible.runtimes.pi.runtime import FALLBACK_EXTENSION_PATH, PiRuntime
from crucible.runtimes.pi.session import PiResult, PiRpcSession
from crucible.runtimes.pi.spawn import SpawnRequest

# The pi tool bridge ships WITH the driver (it is the client half of the engine's
# tool-server contract, not agent content); the composition root loads it via -e.
EXTENSION_PATH = Path(__file__).parent / "extension" / "index.ts"

__all__ = [
    "HostRouter",
    "LocalHost",
    "RemoteHost",
    "RuntimeHost",
    "SpawnRequest",
    "PiHostError",
    "PiError",
    "PiProcessError",
    "PiProtocolError",
    "PiTimeout",
    "PiProfile",
    "PiResult",
    "PiRpcSession",
    "PiRuntime",
    "EXTENSION_PATH",
    "FALLBACK_EXTENSION_PATH",
    "build_pi_profile",
    "narrow_pi_profile",
    "with_tool_env",
    "safe_session_id",
]

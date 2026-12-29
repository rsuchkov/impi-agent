# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the runtime's own settings say, where the engine has to know.

The runtime reads ``settings.json`` from its agent directory (``PI_CODING_AGENT_DIR``)
and ``.pi/settings.json`` from the process's working directory — an agent's
profile directory — the latter over the former. The engine writes neither: it
reads the one value its own timing depends on.
"""

import json
from pathlib import Path

from crucible.runtimes.pi.auth_file import runtime_agent_dir

# The runtime's own default for ``httpIdleTimeoutMs``: how long a request may
# go without a byte from the model before the runtime fails it (and retries,
# or moves to a fallback model). 0 in the settings means never.
DEFAULT_REQUEST_IDLE_TIMEOUT_S = 300.0
_SETTING = "httpIdleTimeoutMs"


def request_idle_timeout_s(profile_dir: Path, agent_dir: Path | None = None) -> float | None:
    """Seconds a request to the model may stay silent before the runtime fails
    it, for a process started in ``profile_dir``: the profile's own setting over
    the runtime's global one over the runtime's default. None when the settings
    say never (0)."""
    value: object = None
    for path in (
        (agent_dir if agent_dir is not None else runtime_agent_dir()) / "settings.json",
        profile_dir / ".pi" / "settings.json",
    ):
        found = _read(path)
        if found is not None:
            value = found
    if value is None:
        return DEFAULT_REQUEST_IDLE_TIMEOUT_S
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return DEFAULT_REQUEST_IDLE_TIMEOUT_S  # the runtime refuses it and keeps its default
    return None if value == 0 else float(value) / 1000.0


def _read(path: Path) -> object:
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return loaded.get(_SETTING) if isinstance(loaded, dict) else None

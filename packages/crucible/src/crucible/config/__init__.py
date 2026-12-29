# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Application settings loaded from environment / .env (pydantic-settings).

No module-level singleton on purpose: ``main.py`` builds one Settings and
injects it by constructor — tests construct their own without env games.

One ``Settings`` class with flat names (``RUNTIME_CONFINEMENT``, not
``RUNTIME__CONFINEMENT``), put together from a part per topic: ``runtime``,
``gateways``, ``tools``, ``scheduler`` and ``storage``, each holding its
fields beside their checks and what is derived from them, over ``base`` —
what more than one part reads, and the settings of no topic. A new setting
goes into the part of its topic, or into ``base`` when it has none; a part
reads its own fields and ``base``'s, never another part's.
"""

from crucible.config.gateways import DELTAS_TEXT, DELTAS_THOUGHTS, DELTAS_WORDS
from crucible.config.runtime import (
    RUNTIME_ANTIGRAVITY,
    RUNTIME_CLAUDE,
    RUNTIME_CODEX,
    RUNTIME_KINDS,
    RUNTIME_PI,
)
from crucible.config.scheduler import SchedulerSettings
from crucible.config.settings import Settings, load_settings
from crucible.config.tools import (
    AUTH_BEARER,
    TOOL_CALL_DEADLINE_S,
    IntegrationsSettings,
    ModelUpstream,
    ToolSettings,
)

__all__ = [
    "AUTH_BEARER",
    "DELTAS_TEXT",
    "DELTAS_THOUGHTS",
    "DELTAS_WORDS",
    "RUNTIME_ANTIGRAVITY",
    "RUNTIME_CLAUDE",
    "RUNTIME_CODEX",
    "RUNTIME_KINDS",
    "RUNTIME_PI",
    "TOOL_CALL_DEADLINE_S",
    "IntegrationsSettings",
    "ModelUpstream",
    "SchedulerSettings",
    "Settings",
    "ToolSettings",
    "load_settings",
]

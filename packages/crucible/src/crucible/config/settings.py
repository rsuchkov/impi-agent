# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings as one object: every part under the same flat names."""

from __future__ import annotations

from crucible.config.gateways import GatewayPart
from crucible.config.runtime import RuntimePart
from crucible.config.scheduler import SchedulerPart
from crucible.config.storage import StoragePart
from crucible.config.tools import ToolPart


class Settings(RuntimePart, GatewayPart, ToolPart, SchedulerPart, StoragePart):
    """Base engine + gateway configuration. An application subclasses this to
    add its own fields.

    The fields, their checks and what is derived from them live with their
    topic, in the part of that name; a check that needs fields of two topics
    belongs here. Two parts must not give a field, a validator or a method
    the same name — the later one would be dropped without a word — which a
    test holds them to."""


def load_settings() -> Settings:
    """Build a Settings instance from the current environment / .env."""
    return Settings()

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the parts of the settings stand on, and the settings that belong to no
one topic: where the configuration is read from, the deployment's agents and
their skill library, its data directory, the gateways an application adds,
the log level — and the keys no field can declare, the ones whose names
carry an agent's or a caller's (``AGENTS_MM_TOKEN__<AGENT>``), read from the
environment and then the ``.env`` file.
"""

from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from dotenv import dotenv_values
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from crucible.ports.chat.gateway import check_app_gateway_kinds


def _app_gateway_kinds(raw: str) -> tuple[str, ...]:
    """APP_GATEWAYS (CSV) as gateway kinds; ValueError naming the setting."""
    try:
        return check_app_gateway_kinds(kind.strip().lower() for kind in raw.split(",") if kind.strip())
    except ValueError as exc:
        raise ValueError(f"APP_GATEWAYS: {exc}") from exc


class SettingsPart(BaseSettings):
    """What a topic's settings are a subclass of (``RuntimePart``,
    ``GatewayPart``, …): the settings more than one topic reads, the ones of
    no topic, and the reading of dynamic keys. ``Settings`` is every part
    together, under the same flat names."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # The application's own families of secret settings, beside the engine's
    # (``inherited_env.RESERVED_PREFIXES``): a runtime process may never be
    # handed them by a pattern, from a profile or from these settings.
    APP_SECRET_PREFIXES: ClassVar[tuple[str, ...]] = ()

    # Agents directory (profiles) + which agents to run. A plain directory, not
    # necessarily a git repo (it may be one, but nothing here assumes it).
    agents_path: str = ""
    agents_enabled: str = ""  # CSV of agent names; empty = all agents in the dir
    # The shared skill library any agent can be given skills from — its own
    # directory (ideally its own git repo). Empty = "_skills" beside the agents,
    # so an existing deployment keeps working without new configuration.
    skills_path: str = ""

    # The default agent: the one the gateways' unsuffixed keys belong to
    # (MATTERMOST_TOKEN, the SLACK_* tokens, COMMAND_TOKENS, REACTION_COMMANDS),
    # and the one /command/default resolves to when more than one agent is running.
    agent_name: str = "assistant"

    # Where the dynamic keys (AGENTS_MM_TOKEN__<AGENT> and the like) are looked up. Explicit
    # (not the class env_file) so tests can point it away from the real .env.
    dotenv_path: str = ".env"

    # Bot-side state.
    data_dir: str = "data"

    # The gateways an application builds of its own beside the engine's (CSV
    # of kinds, "kiosk"): what a profile's ``runtime.tools_by_gateway`` and
    # TOOL_MAX_GRANT_S_BY_GATEWAY may name besides the engine's.
    app_gateways: str = ""

    log_level: str = "INFO"

    @field_validator("app_gateways")
    @classmethod
    def _app_gateways_are_kinds(cls, value: str) -> str:
        _app_gateway_kinds(value)
        return value

    def enabled_agent_names(self) -> list[str] | None:
        """Parsed agents_enabled; None means "all agents found in the repo"."""
        names = [name.strip() for name in self.agents_enabled.split(",") if name.strip()]
        return names or None

    def skills_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent skills override: AGENTS_SKILLS__<AGENT> (CSV, env or .env).
        None means the key is unset (keep the agent.yaml list); a set value — even
        empty — REPLACES it (empty => the agent gets no skills). Unlike _token(),
        this distinguishes "unset" from "set to empty"."""
        return self._csv_override(f"AGENTS_SKILLS__{agent.upper().replace('-', '_')}")

    def app_gateway_kinds(self) -> tuple[str, ...]:
        """APP_GATEWAYS, as gateway kinds (checked when the settings load)."""
        return _app_gateway_kinds(self.app_gateways)

    @property
    def resolved_skills_path(self) -> Path:
        """The shared skill library. Its own directory when configured; otherwise
        ``_skills`` beside the agents, which needs no deployment change."""
        if self.skills_path:
            return Path(self.skills_path)
        return Path(self.agents_path or ".") / "_skills"

    # -- keys whose names carry an agent's or a caller's ---------------------------

    def _token(self, key: str) -> str:
        return os.environ.get(key) or self._dotenv.get(key) or ""

    def _csv_override(self, key: str) -> tuple[str, ...] | None:
        raw = self._override(key)
        if raw is None:
            return None
        return tuple(s.strip() for s in raw.split(",") if s.strip())

    def _override(self, key: str) -> str | None:
        """A dynamic key's raw value — the environment first, then the .env
        file — or None when neither sets it. Unlike ``_token``, tells "set and
        empty" from "unset": for an override, empty is an answer."""
        raw = os.environ.get(key)
        if raw is None:
            raw = self._dotenv.get(key)
        return raw

    @cached_property
    def _dotenv(self) -> dict[str, str]:
        if not self.dotenv_path or not Path(self.dotenv_path).exists():
            return {}
        return {k: v for k, v in dotenv_values(self.dotenv_path).items() if v is not None}

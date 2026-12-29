# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings of the agents' runtime processes: which runtime and model an
agent runs on, how many sessions and for how long, where a conversation's
memory lives, what confines a process
and what of the engine's environment it inherits, and the hosts that run an
agent elsewhere. This is the one part that names the runtimes.
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Self

from pydantic import Field, field_validator, model_validator

from crucible.config.base import SettingsPart
from crucible.config.checks import (
    checked_env_names,
    checked_model_refs,
    checked_ports,
)
from crucible.confinement import (
    GVISOR_NETWORKS,
    GVisor,
    Landlock,
    Mechanism,
    check_mechanism,
)
from crucible.ports.agent.confinement import check_confinement_level
from crucible.ports.agent.model_ref import check_provider_has_model

# The runtimes an agent may run on, as ``runtime.kind`` and ``DEFAULT_RUNTIME``
# spell them: pi, Claude Code and Codex through their ACP adapters, and
# Antigravity, which speaks ACP itself. The
# application maps each word to its driver, in the one module of its own that
# names them.
RUNTIME_PI = "pi"
RUNTIME_CLAUDE = "claude"
RUNTIME_CODEX = "codex"
RUNTIME_ANTIGRAVITY = "antigravity"
RUNTIME_KINDS = (RUNTIME_PI, RUNTIME_CLAUDE, RUNTIME_CODEX, RUNTIME_ANTIGRAVITY)


def _gvisor_name_servers(raw: str) -> tuple[str, ...]:
    """A CSV of IPv4 addresses, each once, or ``ValueError`` naming the key:
    a sandbox's own network carries IPv4, and its resolver takes addresses."""
    servers: list[str] = []
    for item in (p.strip() for p in raw.split(",") if p.strip()):
        try:
            address = ipaddress.IPv4Address(item)
        except ValueError:
            raise ValueError(f"RUNTIME_GVISOR_DNS: {item!r} is not an IPv4 address") from None
        if address.is_loopback:
            raise ValueError(f"RUNTIME_GVISOR_DNS: {item!r} is this machine's loopback, which a sandbox does not reach")
        if str(address) not in servers:
            servers.append(str(address))
    return tuple(servers)


class RuntimePart(SettingsPart):
    """Runtimes, models, sessions and their memory, confinement and the
    process's environment."""

    # -- the runtime and its sessions ----------------------------------------------

    # The runtimes agents run on, by the words a profile's ``runtime.kind``
    # uses, and the one an agent gets when its profile names none. Settings is
    # the boundary where a runtime's name is allowed: the words are chosen
    # here, the drivers behind them by the application.
    default_runtime: str = RUNTIME_PI
    # pi CLI (@earendil-works/pi-coding-agent), assumed on PATH: the path to
    # its binary. The same for the ACP adapters Claude Code and Codex are run
    # through (``claude-agent-acp`` and ``codex-acp``, from the packages of
    # those names), and for Antigravity's own CLI (``agy``).
    pi_bin: str = "pi"
    claude_acp_bin: str = "claude-agent-acp"
    codex_acp_bin: str = "codex-acp"
    antigravity_bin: str = "agy"

    @field_validator("default_runtime")
    @classmethod
    def _default_runtime_is_a_runtime(cls, value: str) -> str:
        word = value.strip().lower()
        if word not in RUNTIME_KINDS:
            raise ValueError(f"DEFAULT_RUNTIME: {value!r} is not one of {', '.join(RUNTIME_KINDS)}")
        return word

    runtime_timeout: float = 180.0  # fallback when agent.yaml omits runtime.timeout
    runtime_max_concurrent_sessions: int = 4
    # A second bound, per agent. 0 = only the global one. Worth setting once the
    # agents have hosts of their own: the global number then bounds a resource
    # this process no longer owns, and one busy agent should not be able to take
    # every slot from the rest.
    runtime_max_sessions_per_agent: int = 0
    runtime_session_idle_ttl: float = 1800.0

    # How long a turn waits for a free slot before giving up with "the engine is
    # full". Rarely reached: with eviction on, a full pool gives up its idlest
    # session instead of making the new turn wait for the idle TTL.
    runtime_acquire_timeout_s: float = 120.0
    runtime_evict_idle_on_pressure: bool = True

    # How often (seconds) the engine's state — sessions alive and busy, turns
    # waiting — is told as telemetry; 0 = never.
    telemetry_state_s: float = Field(default=60.0, ge=0)

    # -- where conversation memory lives -------------------------------------------

    # Where conversation memory lives: default {data_dir}/sessions — a directory
    # per agent, one per conversation in it.
    runtime_session_dir: str = ""

    @property
    def resolved_session_dir(self) -> Path:
        if self.runtime_session_dir:
            return Path(self.runtime_session_dir)
        return Path(self.data_dir) / "sessions"

    @property
    def resolved_homes_dir(self) -> Path:
        """Where a runtime keeps its own files for an agent — a login, settings,
        transcripts: ``{data_dir}/homes/<agent>/<runtime>``, a home per agent per
        runtime (``runtimes.common.homes``). Beside the conversation memory the
        engine keeps itself, in the same volume."""
        return Path(self.data_dir) / "homes"

    @property
    def former_session_dir(self) -> Path | None:
        """Where conversation memory lived before v0.62.0, when the directory
        carried the runtime's name — for ``prepare_runtime_storage`` to move it
        once. None when the operator names the directory: that move is theirs."""
        if self.runtime_session_dir:
            return None
        return Path(self.data_dir) / "pi-sessions"

    # -- the model -----------------------------------------------------------------

    # LLM via a custom OpenAI-compatible endpoint (optional provider extension).
    # Empty when the ChatGPT subscription is used — pi authenticates itself
    # via its own OAuth store (~/.pi/agent/auth.json).
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_verify_ssl: bool = True

    # Default LLM provider/model when an agent's agent.yaml omits them (empty =
    # pass no flag, letting pi use its own ~/.pi/agent/settings.json default).
    # `provider` selects pi's backend (--provider, e.g. openai-codex); `model`
    # picks the model within it (--model). A provider needs a model: the runtime
    # refuses a provider without one (a model alone is fine).
    default_provider: str = ""
    default_model: str = ""
    # Models every agent turns to, in order, when its own fails in a way the
    # runtime retries (CSV of provider/model). An agent's runtime.fallback_models
    # replaces it; AGENTS_FALLBACK_MODELS__<AGENT> replaces both.
    default_fallback_models: str = ""

    @field_validator("default_fallback_models")
    @classmethod
    def _fallback_models_are_refs(cls, value: str) -> str:
        checked_model_refs("DEFAULT_FALLBACK_MODELS", value)
        return value

    @model_validator(mode="after")
    def _a_provider_names_a_model(self) -> Self:
        check_provider_has_model(self.default_provider, self.default_model, "DEFAULT_PROVIDER", "DEFAULT_MODEL")
        return self

    def default_fallback_model_refs(self) -> tuple[str, ...]:
        """DEFAULT_FALLBACK_MODELS as references (checked as the settings load)."""
        return checked_model_refs("DEFAULT_FALLBACK_MODELS", self.default_fallback_models)

    def fallback_models_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent fallback models: AGENTS_FALLBACK_MODELS__<AGENT> (CSV, env
        or .env). None = unset; a set value, even empty, replaces the profile's
        list (empty = no fallback). ValueError, naming the key, for one that is
        not provider/model."""
        key = f"AGENTS_FALLBACK_MODELS__{agent.upper().replace('-', '_')}"
        refs = self._csv_override(key)
        if refs is not None:
            checked_model_refs(key, ",".join(refs))
        return refs

    def model_env_for(self, agent: str) -> dict[str, str]:
        """The model endpoint one agent's processes are given instead of the
        deployment's: ``AGENTS_LLM_BASE_URL__<AGENT>``,
        ``AGENTS_LLM_API_KEY__<AGENT>``, ``AGENTS_LLM_MODEL__<AGENT>`` (env or
        .env, the per-agent family's shape), each replacing the ``LLM_*`` of
        the same name for that agent alone — so a key for a model one agent
        answers with is in that agent's environment and in no other's. Only
        the keys set; {} when the agent runs on the deployment's endpoint."""
        up = agent.upper().replace("-", "_")
        return {
            name: value
            for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
            if (value := self._token(f"AGENTS_{name}__{up}"))
        }

    # -- confinement ---------------------------------------------------------------

    # How far a runtime process is confined (crucible.ports.agent.confinement):
    # conversation, agent or off. Per agent: AGENTS_CONFINEMENT__<AGENT> or
    # runtime.confinement in its profile. Under the default mechanism a
    # kernel without Landlock runs every process unconfined, with a warning.
    runtime_confinement: str = "conversation"
    # What holds a confined process to its scope (crucible.confinement):
    # landlock — rules of this machine's kernel on the process — or gvisor — a
    # sandbox per process, whose kernel is gVisor's and not this machine's.
    # gvisor needs runsc on the machine and is never fallen back from: where a
    # sandbox cannot start, no process does.
    runtime_confinement_mechanism: str = "landlock"
    # gVisor's program, by name or path; the directory it is in holds the
    # rest of the release (gvisor-bin/).
    runtime_gvisor_bin: str = "runsc"
    # gVisor's platform (systrap, kvm); empty = gVisor's own default.
    runtime_gvisor_platform: str = ""
    # A sandbox's network: sandbox — gVisor's own stack: the internet, and of
    # this machine only the loopback ports a process is pointed at (needs
    # passt) — or host: this machine's network as it is, no port restricted.
    runtime_gvisor_network: str = "sandbox"
    # The name servers a sandbox with its own network is told (CSV of IPv4
    # addresses). Empty = this machine's that are not on its loopback.
    runtime_gvisor_dns: str = ""
    # TCP ports a confined runtime process may connect to, at any address (CSV):
    # the model's API and the web, on 443 and 80; the engine adds the tool
    # server's own port. More for one agent: runtime.network_ports in its
    # profile. Empty = the network is not restricted. Needs Landlock ABI 4
    # (Linux 6.7); an older Landlock confines the files and leaves the network.
    runtime_network_ports: str = "443,80"

    @field_validator("runtime_confinement")
    @classmethod
    def _confinement_is_a_level(cls, value: str) -> str:
        try:
            return check_confinement_level(value)
        except ValueError as exc:
            raise ValueError(f"RUNTIME_CONFINEMENT: {exc}") from exc

    @field_validator("runtime_confinement_mechanism")
    @classmethod
    def _mechanism_is_one(cls, value: str) -> str:
        try:
            return check_mechanism(value)
        except ValueError as exc:
            raise ValueError(f"RUNTIME_CONFINEMENT_MECHANISM: {exc}") from exc

    @field_validator("runtime_gvisor_network")
    @classmethod
    def _gvisor_network_is_one(cls, value: str) -> str:
        if value not in GVISOR_NETWORKS:
            raise ValueError(f"RUNTIME_GVISOR_NETWORK: {value!r} is not one of {', '.join(GVISOR_NETWORKS)}")
        return value

    @field_validator("runtime_gvisor_dns")
    @classmethod
    def _gvisor_dns_is_addresses(cls, value: str) -> str:
        _gvisor_name_servers(value)
        return value

    @field_validator("runtime_network_ports")
    @classmethod
    def _network_ports_are_ports(cls, value: str) -> str:
        checked_ports("RUNTIME_NETWORK_PORTS", value)
        return value

    def confinement_mechanism(self) -> Mechanism:
        """What holds a confined process to its scope, as the settings say:
        Landlock, or a gVisor sandbox per process that keeps what it needs
        while it runs under ``{data_dir}/sandboxes``."""
        if self.runtime_confinement_mechanism != GVisor.name:
            return Landlock()
        return GVisor(
            work_dir=(Path(self.data_dir) / "sandboxes").resolve(),
            program=self.runtime_gvisor_bin,
            platform=self.runtime_gvisor_platform,
            network=self.runtime_gvisor_network,  # type: ignore[arg-type]
            dns=_gvisor_name_servers(self.runtime_gvisor_dns),
        )

    def confined_network_ports(self) -> tuple[int, ...]:
        """The TCP ports a confined process may connect to, from
        RUNTIME_NETWORK_PORTS, each once, in order; () = the network is not
        restricted."""
        return checked_ports("RUNTIME_NETWORK_PORTS", self.runtime_network_ports)

    def confinement_for(self, agent: str) -> str | None:
        """Per-agent confinement level from config: AGENTS_CONFINEMENT__<AGENT>
        (env or .env). None = unset (the profile's, else RUNTIME_CONFINEMENT).
        ValueError, naming the key, for a value that is not a level."""
        key = f"AGENTS_CONFINEMENT__{agent.upper().replace('-', '_')}"
        value = os.environ.get(key) or self._dotenv.get(key) or None
        if value is not None:
            try:
                check_confinement_level(value)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
        return value

    # -- the environment a process inherits ----------------------------------------

    # Names (or families, ``PREFIX_*``) of the engine's own environment
    # variables every runtime process inherits beside the base set (CSV).
    # Beside it, every RUNTIME_ENV__<AXIS> key — see runtime_env_names().
    runtime_env: str = ""

    @field_validator("runtime_env")
    @classmethod
    def _runtime_env_names_are_safe(cls, value: str) -> str:
        checked_env_names("RUNTIME_ENV", value, cls.APP_SECRET_PREFIXES)
        return value

    @model_validator(mode="after")
    def _runtime_env_axes_are_safe(self) -> Self:
        # Checked as the settings load, like every other value, rather than
        # when the first process is built.
        self.runtime_env_names()
        return self

    def inherited_env_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent override of the environment names it inherits:
        AGENTS_ENV__<AGENT> (CSV, env or .env). None = unset (keep the
        agent.yaml list); a set value, even empty, replaces it. ValueError,
        naming the key, for a name no process may inherit."""
        key = f"AGENTS_ENV__{agent.upper().replace('-', '_')}"
        names = self._csv_override(key)
        if names is not None:
            checked_env_names(key, ",".join(names), self.APP_SECRET_PREFIXES)
        return names

    def runtime_env_names(self) -> tuple[str, ...]:
        """Names (or globs) of the engine's own environment variables every
        runtime process inherits, beside the base set: RUNTIME_ENV plus every
        RUNTIME_ENV__<AXIS> key. The one family of keys that is not per agent
        (docs/configuration.md): each piece of a deployment that puts a
        variable into the engine's environment for the agents' sake — a
        browser's address, a broker's — declares it under a key of its own,
        because compose overlays cannot merge one list. The environment
        overrides the .env file key by key, as for every other setting."""
        names = list(checked_env_names("RUNTIME_ENV", self.runtime_env, self.APP_SECRET_PREFIXES))
        axes = {**self._dotenv, **os.environ}
        for key in sorted(k for k in axes if k.startswith("RUNTIME_ENV__")):
            names += checked_env_names(key, axes[key], self.APP_SECRET_PREFIXES)
        return tuple(dict.fromkeys(names))

    # -- agents run by a host of their own -----------------------------------------

    # Agent containers. Off = every agent's runtime is a child process of this
    # one, which is what a deployment made before this existed keeps doing.
    # On = the engine asks each agent's own host to run it instead, over the
    # network, and holds none of the agent's dependencies or credentials itself.
    agent_hosts_enabled: bool = False
    # Where an agent's host is. ``{agent}`` is the agent's name; a per-agent
    # AGENTS_HOST_URL__<AGENT> overrides it for one agent.
    agent_host_url: str = "http://agent-{agent}:8427"
    # How long to wait for a host to accept a connection and answer a spawn.
    agent_host_timeout: float = 30.0

    def agent_host_for(self, agent: str) -> tuple[str, str]:
        """(url, token) of the host that runs this agent, or ("", "") when it
        runs here. The token is a dynamic per-agent key written when the agent's
        container is created; without one there is no host, whatever the URL
        says — a host that would accept anybody is not one we will talk to."""
        if not self.agent_hosts_enabled:
            return "", ""
        up = agent.upper().replace("-", "_")
        token = self._token(f"AGENTS_HOST_TOKEN__{up}")
        if not token:
            return "", ""
        url = self._token(f"AGENTS_HOST_URL__{up}") or self.agent_host_url.format(
            agent=agent
        )
        return url, token

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""FsProfileStore: scan a directory of agent profiles and build neutral
``AgentSpec``s.

Runtime-agnostic: it reads only ``agents/<name>/agent.yaml`` (machine settings)
and never touches a concrete runtime — a runtime maps the spec onto its own
profile. Beside the manifest the profile holds ``SYSTEM.md``, the personality a
driver hands its runtime (the loader checks it is there and reads it never),
``skills/<name>/`` for the agent's own skills, and whatever files the runtime
itself keeps.
"""

import logging
import re
from collections.abc import Callable
from pathlib import Path

import yaml

from crucible.ports.agent import (
    DEFAULT_FALLBACK_ON,
    DEFAULT_IDLE_TIMEOUT_S,
    SYSTEM_PROMPT_FILE,
    SYSTEM_PROMPT_OVERRIDE,
    AgentSpec,
    check_system_prompt_mode,
    check_thinking_level,
)
from crucible.ports.agent.confinement import ConfinementLevel, check_confinement_level
from crucible.ports.agent.inherited_env import check_inherited_env
from crucible.ports.agent.model_ref import check_model_ref, check_provider_has_model
from crucible.ports.agent.spec import (
    BUDGET_KEYS,
    DELEGATION_SESSION_PER_TASK,
    DELEGATION_SESSIONS,
    TRUST_CONTEXT_TASK,
    TRUST_CONTEXTS,
    Budget,
    ModelOption,
    TrustedAgent,
)
from crucible.ports.chat.gateway import nameable_gateway_kinds
from crucible.ports.turn import (
    CREDENTIAL_CONNECTION,
    CREDENTIAL_PLATFORM,
    check_credential,
)
from crucible.profiles.errors import ProfileError
from crucible.tool_manifests import MCP_SERVER_TOOLS

# One MCP server's tool, ``mcp__<server>__<tool>``: the server is the group.
_MCP_TOOL_OF = re.compile(r"^mcp__([a-z0-9](?:_?[a-z0-9-])*)__[^*]")

logger = logging.getLogger(__name__)


# A skill from the shared library rather than the agent's own directory.
LIBRARY_PREFIX = "registry:"
# An agent's own skills, beside agent.yaml: skills/<name>/SKILL.md.
OWN_SKILLS_DIR = "skills"


def _resolve_skill(
    ref: str, profile_dir: Path, library: Callable[[str], Path | None] | None
) -> str:
    """Resolve a skill reference to a path. Three forms, in order:
    ``registry:<name>`` is a skill from the shared library; an absolute or
    path-like ref resolves against the profile dir; a bare name is the agent's
    own ``skills/<name>`` — and one kept where a profile kept its skills before
    is refused with where to move it, not handed on as a path to nothing."""
    if ref.startswith(LIBRARY_PREFIX):
        name = ref[len(LIBRARY_PREFIX):].strip()
        # Two different failures, and they used to read as one. "Nobody wired a
        # library" is a bug in the caller and the message has to say so; telling
        # an operator to install a skill they already installed sends them to
        # look in the one place where nothing is wrong.
        if library is None:
            raise ProfileError(
                f"this profile store was built without a skill library, so the "
                f"reference {ref!r} cannot be resolved — whoever constructed it "
                f"has to pass one (library=...)"
            )
        path = library(name)
        if path is None:
            raise ProfileError(
                f"unknown library skill {name!r} — install it first "
                f"(a missing skill would otherwise reach the runtime as a broken path)"
            )
        return str(path)
    if Path(ref).is_absolute():
        return ref
    if "/" not in ref and "\\" not in ref:
        own = profile_dir / OWN_SKILLS_DIR / ref
        if not own.is_dir():
            elsewhere = sorted(p for p in profile_dir.glob(f"*/{OWN_SKILLS_DIR}/{ref}") if p.is_dir())
            if elsewhere:
                raise ProfileError(
                    f"skill {ref!r} is at {elsewhere[0]}; an agent's own skills live at "
                    f"{profile_dir / OWN_SKILLS_DIR}/<name> — move it there"
                )
        return str(own.resolve())
    return str((profile_dir / ref).resolve())


def _check_system_prompt(profile_dir: Path, manifest: Path) -> None:
    """The personality is beside the manifest, or the profile is not a profile:
    without it the runtime would run on its own prompt, as one did silently
    before. One kept a level down — where a profile kept it before — is named,
    with where to move it."""
    if (profile_dir / SYSTEM_PROMPT_FILE).is_file():
        return
    elsewhere = sorted(p for p in profile_dir.glob(f"*/{SYSTEM_PROMPT_FILE}") if p.is_file())
    if elsewhere:
        raise ProfileError(
            f"{manifest}: {SYSTEM_PROMPT_FILE} is at {elsewhere[0]}; it lives beside agent.yaml "
            f"now — move it to {profile_dir / SYSTEM_PROMPT_FILE}"
        )
    raise ProfileError(f"{manifest}: no {SYSTEM_PROMPT_FILE} beside it — the agent's personality is missing")


class FsProfileStore:
    """Loads agent profiles from a directory of ``agents/<name>/agent.yaml`` — the
    user's agents directory or any profiles directory (e.g. the engine's built-in
    agents). A plain directory; nothing here assumes it is a git repo.

    Profiles are read once at construction; ``reload()`` re-scans (hot-reload
    hooks in later). Unknown yaml keys are ignored on purpose — the profiles may
    be newer than the engine.
    """

    def __init__(
        self,
        profiles_path: str | Path,
        *,
        default_timeout: float = 180.0,
        default_provider: str = "",
        default_model: str = "",
        runtimes: tuple[str, ...] = (),
        default_runtime: str = "",
        skills_override: Callable[[str], tuple[str, ...] | None] | None = None,
        inherit_override: Callable[[str], tuple[str, ...] | None] | None = None,
        confinement_override: Callable[[str], str | None] | None = None,
        default_fallback_models: tuple[str, ...] = (),
        fallback_models_override: Callable[[str], tuple[str, ...] | None] | None = None,
        # REQUIRED, with no default on purpose. It had one, and two of the three
        # places that build a store forgot to pass it — one of them for five
        # releases, because the store works perfectly until a profile happens to
        # name a `registry:` skill. A caller that genuinely has no library says
        # so with library=None, out loud, where the decision is made.
        library: Callable[[str], Path | None] | None,
        app_secret_prefixes: tuple[str, ...] = (),
        app_gateways: tuple[str, ...] = (),
    ) -> None:
        # Absolute, so every path a profile hands a runtime is one: a child runs
        # in the profile's directory and reads a relative path from there, not
        # from where the engine started (``AGENTS_PATH=.`` handed the runtime
        # ``agents/<name>/SYSTEM.md``, which it did not find and took as the
        # prompt's text).
        self._root = Path(profiles_path).absolute()
        # The application's own secret families, never inherited by pattern.
        self._app_secret_prefixes = app_secret_prefixes
        # The gateways the application builds of its own, which a profile may
        # name beside the engine's (``Settings.app_gateway_kinds``).
        self._app_gateways = app_gateways
        self._default_timeout = default_timeout
        self._default_provider = default_provider
        self._default_model = default_model
        # The runtimes the application runs agents on, by its words for them,
        # and the one an agent gets when its profile names none. The store
        # checks ``runtime.kind`` against the list and reads nothing into the
        # word: which driver it means is the application's.
        self._runtimes = tuple(dict.fromkeys((*runtimes, default_runtime))) if default_runtime else tuple(runtimes)
        self._default_runtime = default_runtime
        # Per-agent skills override: given the agent name, returns the skill list
        # that replaces agent.yaml's, or None to keep it. Held here (not applied
        # once) so a hot-reload re-applies it. Kept a plain callback so the store
        # stays free of config knowledge.
        self._skills_override = skills_override
        # Same shape for the environment names an agent inherits: a set value
        # replaces the agent.yaml list, None keeps it.
        self._inherit_override = inherit_override
        # The confinement level an operator set for one agent from config.
        self._confinement_override = confinement_override
        # The models an agent turns to when its own fails: the deployment's
        # list unless agent.yaml names one, and an operator's override above both.
        self._default_fallback_models = default_fallback_models
        self._fallback_models_override = fallback_models_override
        # Resolves a shared-library skill name to its directory (None = unknown).
        # A callback for the same reason: the library lives in config, not here.
        self._library = library
        self._specs: dict[str, AgentSpec] = {}
        self.reload()

    def reload(self) -> None:
        agents_dir = self._root / "agents"
        if not agents_dir.is_dir():
            raise ProfileError(f"Profiles path has no agents/ directory: {self._root}")
        specs: dict[str, AgentSpec] = {}
        for manifest in sorted(agents_dir.glob("*/agent.yaml")):
            spec = self._parse(manifest)
            specs[spec.name] = spec
        if not specs:
            raise ProfileError(f"No agent.yaml found under {agents_dir}")
        self._specs = specs
        logger.info("Loaded %d agent profile(s): %s", len(specs), ", ".join(specs))

    def list(self) -> list[AgentSpec]:
        return list(self._specs.values())

    def get(self, name: str) -> AgentSpec:
        try:
            return self._specs[name]
        except KeyError:
            raise ProfileError(
                f"Unknown agent {name!r}; available: {', '.join(self._specs)}"
            ) from None

    # -- internals ----------------------------------------------------------

    def _parse(self, manifest: Path) -> AgentSpec:
        _check_system_prompt(manifest.parent, manifest)
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ProfileError(f"{manifest}: invalid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ProfileError(f"{manifest}: expected a mapping at the top level")

        def require_str(key: str) -> str:
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ProfileError(f"{manifest}: missing or empty required field {key!r}")
            return value.strip()

        name = require_str("name")
        if name != manifest.parent.name:
            raise ProfileError(
                f"{manifest}: name {name!r} must match its directory {manifest.parent.name!r}"
            )

        # The platform account is bound by the per-agent token (env) and its
        # identity is discovered at gateway login — the profile stays neutral
        # and declares no platform username.
        # Neutral runtime-config block: provider/model/timeout/tools/skills — all
        # generic, so it names no concrete runtime.
        runtime = data.get("runtime") or {}
        if not isinstance(runtime, dict):
            raise ProfileError(f"{manifest}: 'runtime' must be a mapping")
        headless = data.get("headless", False)
        if not isinstance(headless, bool):
            raise ProfileError(f"{manifest}: headless must be true or false")
        trusted_agents = _trusted_agents(runtime, manifest)
        budget = _budget(runtime, manifest)
        delegation_session = str(runtime.get("delegation_session") or DELEGATION_SESSION_PER_TASK)
        if delegation_session not in DELEGATION_SESSIONS:
            raise ProfileError(
                f"{manifest}: runtime.delegation_session must be one of {', '.join(DELEGATION_SESSIONS)}"
            )
        tools = runtime.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise ProfileError(f"{manifest}: runtime.tools must be a list of strings")
        for tool in tools:
            # The list is the whole allowlist, so every entry names one tool.
            # A pattern, or an entry that edits the runtime's defaults, would
            # hand the agent tools nobody named. The one pattern allowed names
            # a whole MCP server — `mcp__<server>__*` — whose tools the
            # operator pinned when they declared the server.
            if MCP_SERVER_TOOLS.match(tool):
                continue
            if "*" in tool or tool.strip().startswith(("+", "-")):
                raise ProfileError(
                    f"{manifest}: runtime.tools entry {tool!r}: name each tool — no patterns "
                    "(but `mcp__<server>__*`), no +/- edits of the runtime's defaults"
                )
        confirm = _confirm(manifest, runtime.get("confirm"), tuple(tools))
        tools_by_gateway = _tools_by_gateway(manifest, runtime.get("tools_by_gateway"), tuple(tools), self._app_gateways)
        tools_by_credential = _tools_by_credential(manifest, runtime.get("tools_by_credential"), tuple(tools))
        models = _models(manifest, runtime.get("models"))
        tools_in_channels = (
            _narrowing_list(manifest, "runtime.tools_in_channels", runtime.get("tools_in_channels"), tuple(tools))
            if runtime.get("tools_in_channels") is not None else None
        )
        skills = runtime.get("skills") or []
        if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
            raise ProfileError(f"{manifest}: runtime.skills must be a list of strings")
        # A config override, when present, replaces the agent.yaml list entirely.
        override = self._skills_override(name) if self._skills_override else None
        skill_refs = override if override is not None else tuple(skills)
        skill_paths = tuple(
            _resolve_skill(s, manifest.parent, self._library) for s in skill_refs
        )
        env_names = runtime.get("env") or []
        if not isinstance(env_names, list) or not all(isinstance(e, str) for e in env_names):
            raise ProfileError(f"{manifest}: runtime.env must be a list of variable names")
        # An override is checked where it is read, and its error names its own
        # key: the operator is sent to the setting, not to an agent.yaml that
        # is fine.
        inherit_override = _read_override(self._inherit_override, name)
        if inherit_override is not None:
            inherit = inherit_override
        else:
            inherit = tuple(env_names)
            for pattern in inherit:
                try:
                    check_inherited_env(pattern, reserved=self._app_secret_prefixes)
                except ValueError as exc:
                    raise ProfileError(f"{manifest}: runtime.env entry {exc}") from exc
        overridden = _read_override(self._confinement_override, name)
        confinement: ConfinementLevel | None = None
        if overridden is not None:
            confinement = check_confinement_level(overridden)  # checked already, under its own key
        elif runtime.get("confinement") is not None:
            try:
                confinement = check_confinement_level(str(runtime["confinement"]))
            except ValueError as exc:
                raise ProfileError(f"{manifest}: runtime.confinement: {exc}") from exc
        readable = _confinement_paths(runtime, "confinement_read", manifest)
        writable = _confinement_paths(runtime, "confinement_write", manifest)
        network_ports = _network_ports(runtime, manifest)
        shared_dirs = _shared_dirs(runtime, manifest)
        timeout = runtime.get("timeout", self._default_timeout)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ProfileError(f"{manifest}: runtime.timeout must be a positive number")
        kind = self._runtime_kind(runtime, manifest)
        provider = str(runtime["provider"]).strip() if runtime.get("provider") else None
        model = str(runtime["model"]).strip() if runtime.get("model") else None
        # Blank is unset, here as in the settings. The deployment's defaults
        # describe its default runtime's backend; an agent on another runtime
        # is left to that runtime's own default rather than handed a provider
        # it cannot call.
        if not kind or kind == self._default_runtime:
            provider = provider or self._default_provider.strip() or None
            model = model or self._default_model.strip() or None
        try:
            check_provider_has_model(provider or "", model or "", "runtime.provider", "runtime.model")
        except ValueError as exc:
            raise ProfileError(f"{manifest}: {exc} (or the deployment's default model)") from exc
        fallback_models = self._fallback_models(name, runtime, manifest, on_default=not kind or kind == self._default_runtime)
        fallback_on = _fallback_on(runtime, manifest)
        idle_timeout = runtime.get("idle_timeout", DEFAULT_IDLE_TIMEOUT_S)
        if not isinstance(idle_timeout, (int, float)) or idle_timeout < 0:
            raise ProfileError(f"{manifest}: runtime.idle_timeout must be a number of seconds, 0 for never")
        wrap_up_after = runtime.get("wrap_up_after", 0)
        if not isinstance(wrap_up_after, (int, float)) or wrap_up_after < 0:
            raise ProfileError(f"{manifest}: runtime.wrap_up_after must be a number of seconds, 0 for never")
        if wrap_up_after and wrap_up_after >= timeout:
            raise ProfileError(
                f"{manifest}: runtime.wrap_up_after ({wrap_up_after}) must come before runtime.timeout ({timeout})"
            )
        loop_guard = _loop_guard(runtime, manifest)
        thinking = ""
        if runtime.get("thinking") is not None:
            try:
                thinking = check_thinking_level(str(runtime["thinking"]))
            except ValueError as exc:
                raise ProfileError(f"{manifest}: runtime.thinking: {exc}") from exc
        session_control = _yes_or_no(manifest, runtime, "session_control")
        project_instructions = _yes_or_no(manifest, runtime, "project_instructions")
        system_prompt_mode = SYSTEM_PROMPT_OVERRIDE
        if runtime.get("system_prompt") is not None:
            try:
                system_prompt_mode = check_system_prompt_mode(str(runtime["system_prompt"]))
            except ValueError as exc:
                raise ProfileError(f"{manifest}: runtime.system_prompt: {exc}") from exc

        return AgentSpec(
            name=name,
            display_name=str(data.get("display_name") or name),
            role=require_str("role"),
            description=str(data.get("description") or ""),
            profile_dir=manifest.parent,
            # agent.yaml value wins; else the store's default; else None (runtime decides).
            runtime=kind,
            system_prompt_mode=system_prompt_mode,
            provider=provider,
            model=model,
            timeout=float(timeout),
            idle_timeout=float(idle_timeout),
            wrap_up_after=float(wrap_up_after),
            loop_guard=loop_guard,
            thinking=thinking,
            tools=tuple(tools),
            builtins_to_confirm=confirm,
            tools_by_gateway=tools_by_gateway,
            tools_by_credential=tools_by_credential,
            tools_in_channels=tools_in_channels,
            models=models,
            skills=skill_paths,
            inherit=inherit,
            confinement=confinement,
            confinement_readable=readable,
            confinement_writable=writable,
            network_ports=network_ports,
            shared_dirs=shared_dirs,
            fallback_models=fallback_models,
            fallback_on=fallback_on,
            headless=headless,
            trusted_agents=trusted_agents,
            delegation_session=delegation_session,
            budget=budget,
            session_control=session_control,
            project_instructions=project_instructions,
        )

    def _runtime_kind(self, runtime: dict, manifest: Path) -> str:
        """``runtime.kind`` checked against the application's words, or the
        default; a profile naming a runtime where the application offers no
        choice is refused too, rather than run on another."""
        raw = runtime.get("kind")
        if raw is None:
            return self._default_runtime
        kind = str(raw).strip()
        if kind in self._runtimes:
            return kind
        offered = ", ".join(self._runtimes) if self._runtimes else "none — this application runs agents on one runtime"
        raise ProfileError(f"{manifest}: runtime.kind {kind!r} is not one of the runtimes here: {offered}")

    def _fallback_models(self, name: str, runtime: dict, manifest: Path, *, on_default: bool) -> tuple[str, ...]:
        """The list as configured, each entry checked; what the runtime makes
        of it (skipping the agent's own model, repeats) is the runtime's. The
        deployment's default list is its default runtime's, as its default
        model is: an agent on another runtime is not handed it."""
        overridden = _read_override(self._fallback_models_override, name)
        if overridden is not None:
            refs, where = overridden, "the override"  # checked already, under its own key
        elif runtime.get("fallback_models") is not None:
            raw = runtime["fallback_models"]
            if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
                raise ProfileError(f"{manifest}: runtime.fallback_models must be a list of provider/model")
            refs, where = tuple(raw), f"{manifest}: runtime.fallback_models"
        elif on_default:
            refs, where = self._default_fallback_models, "the default fallback models"
        else:
            refs, where = (), "the default fallback models"
        try:
            return tuple(check_model_ref(ref) for ref in refs)
        except ValueError as exc:
            raise ProfileError(f"{where}: {exc}") from exc


def _read_override[T](read: Callable[[str], T | None] | None, agent: str) -> T | None:
    """A configured override for ``agent``, or None — its own error, naming its
    key, as a ProfileError."""
    if read is None:
        return None
    try:
        return read(agent)
    except ValueError as exc:
        raise ProfileError(str(exc)) from exc


def _fallback_on(runtime: dict, manifest: Path) -> tuple[str, ...]:
    """The failure texts the profile names as patterns, each one that compiles;
    the default list when the profile says nothing, none for an empty list."""
    if runtime.get("fallback_on") is None:
        return DEFAULT_FALLBACK_ON
    raw = runtime["fallback_on"]
    if not isinstance(raw, list) or not all(isinstance(r, str) and r for r in raw):
        raise ProfileError(f"{manifest}: runtime.fallback_on must be a list of regular expressions over the error text")
    for pattern in raw:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ProfileError(f"{manifest}: runtime.fallback_on: {pattern!r} is not a regular expression ({exc})") from exc
    return tuple(raw)


def _loop_guard(runtime: dict, manifest: Path) -> bool | dict[str, int] | None:
    """``runtime.loop_guard``: ``true`` for the runtime's defaults, a map of
    limits to whole numbers (0 turns a rule off; a key the runtime does not
    know is its to ignore), ``false`` or absent for none. An empty map names
    no limit of its own and means the defaults, as ``true`` does — the engine
    checks the shape, never the names: the limits are the runtime's."""
    raw = runtime.get("loop_guard")
    if raw is None or raw is False:
        return None
    if raw is True:
        return True
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0 for k, v in raw.items()
    ):
        raise ProfileError(f"{manifest}: runtime.loop_guard must be true, false or a map of limits to whole numbers")
    return dict(raw) if raw else True


# A shared directory's name: a path segment and a variable's tail — lowercase
# letters, digits and hyphens, so it cannot climb out of the root or carry a
# character an environment variable's name cannot.
SHARED_DIR_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _shared_dirs(runtime: dict, manifest: Path) -> tuple[str, ...]:
    """``runtime.shared_dirs``: a list of names, each once."""
    raw = runtime.get("shared_dirs") or []
    if not isinstance(raw, list) or not all(isinstance(n, str) and SHARED_DIR_NAME.match(n) for n in raw):
        raise ProfileError(
            f"{manifest}: runtime.shared_dirs must be a list of names (lowercase letters, digits, hyphens)"
        )
    return tuple(dict.fromkeys(raw))


def _budget(runtime: dict, manifest: Path) -> Budget:
    """``runtime.budget``: a map of ``tokens_per_turn``, ``tokens_per_day``,
    ``usd_per_day``, ``tokens_per_day_per_person``, ``usd_per_day_per_person``
    to numbers of zero or more (tokens whole); absent = no limit."""
    raw = runtime.get("budget")
    if raw is None:
        return Budget()
    if not isinstance(raw, dict):
        raise ProfileError(f"{manifest}: runtime.budget must be a map of {', '.join(BUDGET_KEYS)} to numbers")
    unknown = set(raw) - set(BUDGET_KEYS)
    if unknown:
        raise ProfileError(f"{manifest}: runtime.budget has unknown keys: {', '.join(sorted(unknown))}")
    values: dict[str, int | float] = {}
    for key, value in raw.items():
        whole = key.startswith("tokens")
        if isinstance(value, bool) or not isinstance(value, int | float) or value < 0 or (whole and not isinstance(value, int)):
            raise ProfileError(
                f"{manifest}: runtime.budget.{key} must be a {'whole number' if whole else 'number'} of zero or more"
            )
        values[key] = int(value) if whole else float(value)
    return Budget(**values)  # type: ignore[arg-type]


def _trusted_agents(runtime: dict, manifest: Path) -> tuple[TrustedAgent, ...]:
    """``runtime.trusted_agents``: a list of agent names (everything default),
    or a mapping of name to ``{secrets: [names], connections: bool, context:
    task|conversation}``, each name once."""
    raw = runtime.get("trusted_agents")
    if raw is None:
        return ()
    shape = (
        f"{manifest}: runtime.trusted_agents must be a list of agent names or a mapping of name to "
        "{secrets, connections, context, outlives_turn}"
    )
    entries: list[tuple[str, dict]] = []
    if isinstance(raw, list):
        if not all(isinstance(n, str) and n.strip() for n in raw):
            raise ProfileError(shape)
        entries = [(n.strip(), {}) for n in raw]
    elif isinstance(raw, dict):
        for name, body in raw.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(body, dict | type(None)):
                raise ProfileError(shape)
            entries.append((name.strip(), body or {}))
    else:
        raise ProfileError(shape)
    out: dict[str, TrustedAgent] = {}
    for name, body in entries:
        unknown = set(body) - {"secrets", "connections", "context", "outlives_turn"}
        if unknown:
            raise ProfileError(f"{manifest}: runtime.trusted_agents.{name} has unknown keys: {', '.join(sorted(unknown))}")
        secrets = body.get("secrets") or []
        if not isinstance(secrets, list) or not all(isinstance(s, str) and s.strip() for s in secrets):
            raise ProfileError(f"{manifest}: runtime.trusted_agents.{name}.secrets must be a list of secret names")
        connections = body.get("connections") or []
        if isinstance(connections, bool) or not isinstance(connections, list) or not all(
            isinstance(c, str) and c.strip() for c in connections
        ):
            raise ProfileError(
                f"{manifest}: runtime.trusted_agents.{name}.connections names the providers handed over, "
                "e.g. [jira]; true or false is no longer accepted"
            )
        context = str(body.get("context") or TRUST_CONTEXT_TASK)
        if context not in TRUST_CONTEXTS:
            raise ProfileError(
                f"{manifest}: runtime.trusted_agents.{name}.context must be one of {', '.join(TRUST_CONTEXTS)}"
            )
        outlives = body.get("outlives_turn", False)
        if not isinstance(outlives, bool):
            raise ProfileError(f"{manifest}: runtime.trusted_agents.{name}.outlives_turn must be true or false")
        out[name] = TrustedAgent(
            name=name, secrets=tuple(dict.fromkeys(s.strip() for s in secrets)),
            connections=tuple(dict.fromkeys(c.strip() for c in connections)), context=context,
            outlives_turn=outlives,
        )
    return tuple(out.values())


def _network_ports(runtime: dict, manifest: Path) -> tuple[int, ...]:
    """``runtime.network_ports``: a list of TCP ports, each once."""
    raw = runtime.get("network_ports") or []
    if not isinstance(raw, list) or not all(isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in raw):
        raise ProfileError(f"{manifest}: runtime.network_ports must be a list of TCP ports (1–65535)")
    return tuple(dict.fromkeys(raw))


def _confinement_paths(runtime: dict, key: str, manifest: Path) -> tuple[Path, ...]:
    """A list of paths under ``runtime.<key>``, made absolute: a relative one is
    relative to the agent's own directory."""
    raw = runtime.get(key) or []
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise ProfileError(f"{manifest}: runtime.{key} must be a list of paths")
    return tuple((manifest.parent / p).resolve() if not Path(p).is_absolute() else Path(p) for p in raw)


def _yes_or_no(manifest: Path, runtime: dict, key: str) -> bool:
    """A ``runtime`` setting that is on or off, off when not said."""
    value = runtime.get(key, False)
    if not isinstance(value, bool):
        raise ProfileError(f"{manifest}: runtime.{key} must be true or false")
    return value


def _confirm(manifest: Path, raw: object, tools: tuple[str, ...]) -> tuple[str, ...]:
    """``runtime.confirm``: the built-in tools of ``runtime.tools`` a person is
    asked about before each call — each named as ``runtime.tools`` writes it,
    once. Which of them are built-ins is the runtime's to say, when its
    driver maps the profile."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        raise ProfileError(f"{manifest}: runtime.confirm must be a list of tool names")
    names: list[str] = []
    for name in raw:
        if not name.strip():
            raise ProfileError(f"{manifest}: runtime.confirm has an empty tool name")
        if name not in tools:
            raise ProfileError(
                f"{manifest}: runtime.confirm names {name!r}, which runtime.tools does not: "
                "a person is asked about the calls of a tool the agent has"
            )
        if name not in names:
            names.append(name)
    return tuple(names)


def _tools_by_credential(
    manifest: Path, raw: object, tools: tuple[str, ...],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``runtime.tools_by_credential``: what of ``runtime.tools`` a conversation
    may use by what its model is called with — ``platform`` or ``connection``
    — in the forms ``tools_by_gateway`` takes."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ProfileError(f"{manifest}: runtime.tools_by_credential must be a mapping of credential to a list of tools")
    out: list[tuple[str, tuple[str, ...]]] = []
    for kind, names in raw.items():
        if kind not in (CREDENTIAL_PLATFORM, CREDENTIAL_CONNECTION):
            raise ProfileError(
                f"{manifest}: runtime.tools_by_credential names {kind!r}; a credential is "
                f"{CREDENTIAL_PLATFORM} or {CREDENTIAL_CONNECTION}"
            )
        out.append((kind, _narrowing_list(manifest, f"runtime.tools_by_credential.{kind}", names, tools)))
    return tuple(out)


def _models(manifest: Path, raw: object) -> tuple[ModelOption, ...]:
    """``runtime.models``: the models a conversation may be entitled to beside
    the agent's own — each a ``provider/model`` (called with the platform's
    key) or ``{model: provider/model, credential: connection:<provider>}``."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ProfileError(f"{manifest}: runtime.models must be a list of provider/model, or of {{model, credential}}")
    out: list[ModelOption] = []
    for entry in raw:
        credential = CREDENTIAL_PLATFORM
        if isinstance(entry, dict):
            if set(entry) - {"model", "credential"} or "model" not in entry:
                raise ProfileError(f"{manifest}: an entry of runtime.models is provider/model, or {{model, credential}}")
            try:
                credential = check_credential(str(entry.get("credential") or CREDENTIAL_PLATFORM))
            except ValueError as exc:
                raise ProfileError(f"{manifest}: runtime.models: {exc}") from exc
            entry = entry["model"]
        if not isinstance(entry, str):
            raise ProfileError(f"{manifest}: an entry of runtime.models is provider/model, or {{model, credential}}")
        try:
            ref = check_model_ref(entry)
        except ValueError as exc:
            raise ProfileError(f"{manifest}: runtime.models: {exc}") from exc
        out.append(ModelOption(ref, credential))
    return tuple(out)


def _tools_by_gateway(
    manifest: Path, raw: object, tools: tuple[str, ...], app_gateways: tuple[str, ...] = (),
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``runtime.tools_by_gateway``: a mapping of gateway kind to the tools a
    conversation there may use — a list of names from ``runtime.tools`` (or of
    an MCP server's tools whose ``mcp__<server>__*`` is there), or
    ``{except: [names]}`` for every entry of ``runtime.tools`` but those, each
    an entry of the list as written. Either way the agent's list stays the
    ceiling and a gateway's can only narrow it; the ``except`` form is unrolled
    here, so a tool added to ``runtime.tools`` later reaches that gateway too."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ProfileError(f"{manifest}: runtime.tools_by_gateway must be a mapping of gateway to a list of tools")
    out: list[tuple[str, tuple[str, ...]]] = []
    for gateway, names in raw.items():
        if gateway not in nameable_gateway_kinds(app_gateways):
            raise ProfileError(
                f"{manifest}: runtime.tools_by_gateway names {gateway!r}; a gateway is one of "
                f"{', '.join(nameable_gateway_kinds(app_gateways))}"
            )
        out.append((gateway, _narrowing_list(manifest, f"runtime.tools_by_gateway.{gateway}", names, tools)))
    return tuple(out)


def _narrowing_list(manifest: Path, where: str, raw: object, tools: tuple[str, ...]) -> tuple[str, ...]:
    """A list that narrows ``runtime.tools``: names from it (or of an MCP
    server's tools whose ``mcp__<server>__*`` is there), or ``{except:
    [names]}`` for every entry but those, unrolled here so a tool added to
    ``runtime.tools`` later is in the narrowed list too."""
    names = raw
    if isinstance(names, dict):
        if set(names) != {"except"} or not isinstance(names["except"], list) or not all(isinstance(n, str) for n in names["except"]):
            raise ProfileError(f"{manifest}: {where} is a list of tool names, or {{except: [names]}}")
        for name in names["except"]:
            if name not in tools:
                raise ProfileError(f"{manifest}: {where}.except names {name!r}, which runtime.tools does not list as written")
        names = [t for t in tools if t not in names["except"]]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ProfileError(f"{manifest}: {where} must be a list of tool names, or {{except: [names]}}")
    for name in names:
        if name in tools:
            continue
        of_server = _MCP_TOOL_OF.match(name)
        if of_server and f"mcp__{of_server.group(1)}__*" in tools:
            continue
        raise ProfileError(f"{manifest}: {where} names {name!r}, which runtime.tools does not: a narrowing list cannot add to it")
    return tuple(names)

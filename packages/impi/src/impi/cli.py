"""impi's command-line interface (console script `impi`): provision agents and
Mattermost credentials from a terminal, on the same core the create_agent
engine tool uses. Interactive by default; fully flag-driven with --yes so the
installer can run it inside the container (`compose run --rm impi impi ...`).

Deliberately stdlib-only for the UI (argparse + input + a little ANSI): the
branded installer TUI lives in bash, and the runtime image stays lean.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import logging
import os
import secrets
import shlex
import shutil
import sys
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import httpx
from pydantic import ValidationError

from crucible import sessions_cli
from crucible.config import RUNTIME_KINDS, RUNTIME_PI
from crucible.confinement import NET_ABI, GVisor, inside_gvisor, landlock_abi
from crucible.connections import (
    Connections,
    ConnectionsError,
    NotConnected,
    ProviderUnavailable,
)
from crucible.connections.audit import AUDIT_LOGGER, VIA_COMMAND
from crucible.mcp import (
    CALL_TIMEOUT_S,
    MCP_DIR,
    TRUST_TRUSTED,
    TRUST_UNTRUSTED,
    McpConfigError,
    McpError,
    McpLibrary,
    McpServer,
    Snapshot,
    destructive,
    file_arguments,
    mcp_tool_name,
    requires_confirmation,
    server_from_yaml,
)
from crucible.mcp.library import LIST_AS_VALUES
from crucible.mcp.protocol import REFUSED
from crucible.mcp.service import default_transport, take_snapshot
from crucible.mcp.tools import connection_headers
from crucible.ports.agent import AgentSpec
from crucible.ports.tasks import TaskError
from crucible.process_scopes import AgentProcessScopes
from crucible.profiles import CompositeProfileStore
from crucible.profiles.errors import ProfileError
from crucible.profiles.loader import FsProfileStore
from crucible.scheduler.admin import TaskAdmin, local_time
from crucible.scheduler.health import ALIVE, liveness
from crucible.scheduler.triggers import from_iso, to_iso, utc_now
from crucible.session_retention import ForgetMemory
from crucible.skills import (
    SkillError,
    SkillLibrary,
    assign_skill,
    assigned_skills,
    declared_tools,
    install,
    stage,
    unassign_skill,
)
from crucible.store import open_store
from crucible.store.base import SchemaRevisions, Store
from impi import provisioning as prov
from impi.agent_containers import RenderError, sync
from impi.config import ImpiSettings, load_settings
from impi.connections import build_connections, user_of
from impi.deployment_report import (
    INSIDE_GVISOR_WARNING,
    GVisorState,
    agents_dir_extensions,
    confinement_report,
    connections_report,
    gvisor_network_line,
    needs_receiver,
    network_line,
    select_specs,
    shared_dirs_line,
)
from impi.escape import EscapeError, build_plan, parse_map, render_nul, render_text
from impi.gateways import resolve_gateway, resolve_gateways
from impi.profiles import open_profile_stores
from impi.runtimes import (
    acp_runtime_reports,
    fallback_lines,
    kept_elsewhere_lookup,
    login_command,
    memory_forgetter,
    profile_scaffold,
)
from impi.skill_tools import bundled_skill

# --- tiny ANSI helpers -------------------------------------------------------

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _sgr(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def _bold(text: str) -> str:
    return _sgr("1", text)


def _dim(text: str) -> str:
    return _sgr("2", text)


def _ok(text: str) -> None:
    print(_sgr("32", "✔ ") + text)


def _warn(text: str) -> None:
    print(_sgr("33", "! ") + text)


def _fail(text: str) -> None:
    print(_sgr("31", "✘ ") + text, file=sys.stderr)


def _prompt(label: str, default: str = "", *, secret: bool = False) -> str:
    suffix = _dim(f" [{default}]") if default else ""
    while True:
        if secret:
            value = getpass.getpass(f"{_bold(label)}: ")
        else:
            value = input(f"{_bold(label)}{suffix}: ").strip()
        if value:
            return value
        if default:
            return default
        print(_dim("  (a value is required)"))


def _confirm(question: str, default: bool = True) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{_bold(question)} {_dim(hint)} ").strip().lower()
    except EOFError:
        # Nobody is there to answer (a pipe, a container with no TTY). Refusing
        # is the safe reading of silence; --yes is how a script says yes.
        print(_dim("  (nothing to read the answer from — pass --yes)"))
        return False
    if not answer:
        return default
    return answer in ("y", "yes", "д", "да")


# --- shared plumbing ----------------------------------------------------------


def _settings() -> ImpiSettings:
    return load_settings()


def _prov_defaults(env_file: str) -> prov.CreateAgentSettings:
    # _env_file is a runtime-only pydantic-settings kwarg pyright cannot see.
    return prov.CreateAgentSettings(_env_file=env_file)  # pyright: ignore[reportCallIssue]


def _apply_env(env_file: str, updates: dict[str, str]) -> None:
    for key, value in updates.items():
        prov.set_env_key(env_file, key, value)
        _ok(f"{key} -> {env_file}")


def _reload_hint() -> None:
    """A skill assignment only changes an existing agent's config, so a reload is
    enough — no restart, and live conversations keep their memory."""
    print()
    print(
        _bold("Reload to apply: ")
        + "an agent picks up its new skills on the next turn.\n"
        + _dim("  deployment: `impi reload`; dev checkout: `make reload`")
    )


def _restart_hint() -> None:
    print()
    print(
        _bold("Restart required: ")
        + "new agents are enumerated at engine startup.\n"
        + _dim("  deployment: run `impi restart` on the host; dev checkout: "
               "`make stop && make run-bg`")
    )


# --- impi agent add -----------------------------------------------------------


def _cmd_agent_add(args: argparse.Namespace) -> int:
    settings = _settings()
    env_file = args.env_file or settings.dotenv_path
    defaults = _prov_defaults(env_file)
    interactive = not args.yes

    name: str = args.name or ""
    if not name and interactive:
        name = _prompt("Agent name (slug)")
    if not name:
        _fail("--name is required with --yes")
        return 2
    if not prov.AGENT_NAME_RE.match(name):
        _fail(f"invalid agent name {name!r}: lowercase letters, digits, hyphens")
        return 2
    role: str = args.role or ""
    if not role and interactive:
        role = _prompt("Role (one line)", "assistant")
    if not role:
        _fail("--role is required with --yes")
        return 2
    display_name: str = args.display_name or ""
    if not display_name and interactive:
        display_name = _prompt("Display name", name.replace("-", " ").title())
    display_name = display_name or name
    description: str = args.description or ""
    if not description and interactive:
        description = input(f"{_bold('Description')} {_dim('(optional)')}: ").strip()

    gateway = args.gateway or settings.gateway
    agents_dir = args.agents_dir or defaults.agents_path or settings.agents_path
    if not agents_dir:
        _fail("no agents directory (pass --agents-dir or set AGENTS_PATH)")
        return 2

    updates: dict[str, str] = {}
    mm_url = args.mm_url or defaults.mattermost_url or settings.mattermost_url
    admin_token = args.admin_token or defaults.admin_token
    bot_token: str = args.bot_token or ""
    if gateway == "mattermost":
        if bot_token:
            admin_token = ""  # an explicit token wins over auto-provisioning
        elif not admin_token:
            if interactive:
                print(_dim(
                    "No admin token configured — create a bot manually in the "
                    "Mattermost System Console and paste its token."
                ))
                bot_token = _prompt("Bot access token", secret=True)
            else:
                _fail("need --admin-token or --bot-token with --yes")
                return 2
    elif gateway == "slack":
        slack_bot: str = args.slack_bot_token or ""
        if not slack_bot and interactive:
            slack_bot = _prompt("Slack bot token (xoxb-...)", secret=True)
        slack_app: str = args.slack_app_token or ""
        if not slack_app and interactive:
            slack_app = _prompt("Slack app token (xapp-...)", secret=True)
        if not slack_bot or not slack_app:
            _fail("slack agents need --slack-bot-token and --slack-app-token")
            return 2
        updates[prov.agent_env_key(name, "SLACK_BOT_TOKEN")] = slack_bot
        updates[prov.agent_env_key(name, "SLACK_APP_TOKEN")] = slack_app
    elif gateway in ("ws", "http"):
        # No per-agent credentials: the callers authorize against the hub with
        # their own tokens (impi ws add-service / impi http add-caller).
        pass
    else:
        _fail(f"unknown gateway {gateway!r}")
        return 2

    if interactive and not _confirm(f"Create agent '{name}' ({gateway})?"):
        print("aborted")
        return 1

    try:
        profile_dir = prov.write_agent_profile(
            agents_dir,
            name=name,
            role=role,
            display_name=display_name,
            description=description,
            runtime=args.runtime or "",
            scaffold=profile_scaffold(args.runtime or settings.default_runtime),
        )
        _ok(f"profile: {profile_dir}")
        if gateway == "mattermost":
            if bot_token:
                token = bot_token
            else:
                creds = asyncio.run(
                    prov.provision_mm_bot(
                        mm_url,
                        admin_token,
                        username=name,
                        display_name=display_name,
                        description=description,
                        team=args.team or defaults.team,
                    )
                )
                token = creds.token
                _ok(f"bot @{creds.username} provisioned"
                    + (f" (team: {creds.team})" if creds.team else ""))
            updates[prov.agent_env_key(name)] = token
    except prov.ProvisioningError as exc:
        _fail(str(exc))
        return 2

    if gateway != settings.gateway:
        updates[prov.agent_env_key(name, "GATEWAY")] = gateway
    _apply_env(env_file, updates)
    if gateway == "ws" and not settings.ws_services():
        print(_dim(
            "No ws client services yet — register one with "
            "`impi ws add-service <name>` so something can talk to this agent."
        ))
    if gateway == "http" and not settings.http_callers():
        print(_dim(
            "No http callers yet — register one with "
            "`impi http add-caller <name>` so something can talk to this agent."
        ))
    _restart_hint()
    return 0


# --- impi agent list ----------------------------------------------------------


def _cmd_agent_list(args: argparse.Namespace) -> int:
    settings = _settings()
    agents_dir = args.agents_dir or settings.agents_path
    if not agents_dir:
        _fail("no agents directory (set AGENTS_PATH)")
        return 2
    try:
        # The library, like the engine passes it: a profile naming a
        # `registry:` skill is unresolvable without one, and these commands read
        # the same profiles the engine does.
        store = FsProfileStore(
            agents_dir, library=_library(args).path_if_present,
            app_secret_prefixes=ImpiSettings.APP_SECRET_PREFIXES, app_gateways=settings.app_gateway_kinds(),
            runtimes=RUNTIME_KINDS, default_runtime=settings.default_runtime,
        )
    except ProfileError as exc:
        _fail(str(exc))
        return 2
    for spec in store.list():
        if spec.headless:
            # No gateway, no token to look for: reached by a task alone.
            gateways, status = "-", _sgr("32", "headless: reached by delegation")
        else:
            kinds = settings.gateways_for(spec.name)
            # Runnable on a gateway when its token(s) are set; the resolver logs the rest.
            runnable = {cfg.kind for cfg in resolve_gateways(settings, spec.name)}
            gateways = ",".join(kinds)
            has_token = all(kind in runnable for kind in kinds)
            status = _sgr("32", "token ok") if has_token else _sgr("33", "no token")
        if settings.model_env_for(spec.name):
            status += "  " + _sgr("36", "own model endpoint")
        print(f"{_bold(spec.name):<32} {spec.role:<24} {gateways:<12} {status}")
    return 0


# --- impi agent render ---------------------------------------------------------


def _cmd_agent_render(args: argparse.Namespace) -> int:
    """Write the compose file, per-agent Dockerfiles and per-agent tokens that
    give each agent a container of its own.

    Run inside the engine, because that is what knows the profiles; the files
    land in the mounted conf directory, where the host's `impi agent sync` picks
    them up and builds. Only the agents in the agents DIRECTORY get containers —
    an engine-owned agent lives in the engine's own image and has no profile out
    there to mount.
    """
    settings = _settings()
    agents_dir = args.agents_dir or settings.agents_path
    if not agents_dir:
        _fail("no agents directory (set AGENTS_PATH)")
        return 2
    try:
        # The library, like the engine passes it: a profile naming a
        # `registry:` skill is unresolvable without one, and these commands read
        # the same profiles the engine does.
        store = FsProfileStore(
            agents_dir, library=_library(args).path_if_present,
            app_secret_prefixes=ImpiSettings.APP_SECRET_PREFIXES, app_gateways=settings.app_gateway_kinds(),
            runtimes=RUNTIME_KINDS, default_runtime=settings.default_runtime,
        )
    except ProfileError as exc:
        _fail(str(exc))
        return 2
    conf_dir = Path(args.conf_dir) if args.conf_dir else Path(settings.dotenv_path).parent
    # Where the broker's identities are mounted in THIS container. Read from the
    # environment rather than assumed: it is the secret tool's variable, and the
    # engine only knows it because the same directory is mounted here.
    certs = os.environ.get("SECRET_BROKER_CERTS_DIR", "")
    try:
        notes = sync(
            store.list(),
            dotenv_path=settings.dotenv_path,
            conf_dir=conf_dir,
            agents_path=Path(agents_dir),
            with_vault=args.with_vault,
            with_browser=args.with_browser,
            rootless=args.rootless,
            certs_dir=Path(certs) if certs else None,
            extensions=settings.runtime_extension_names(),
        )
    except (RenderError, ValueError) as exc:
        _fail(str(exc))
        return 2
    for note in notes:
        print(note)
    print(f"wrote {conf_dir / 'agents.compose.yaml'}")
    return 0


# --- impi agent argv -------------------------------------------------------------


def _cmd_agent_argv(args: argparse.Namespace) -> int:
    """How to start this agent's pi by hand, on the operator's host: the
    working directory, the environment and the arguments — built by the same
    code that spawns it here, with this container's paths rewritten into the
    host's through --map. `impi escape` is the caller; `--format nul` is for it,
    `text` for a person."""
    settings = _settings()
    try:
        user_store, engine_store = open_profile_stores(
            settings, _library(args), agents_path=args.agents_dir
        )
        maps = [parse_map(spec) for spec in args.map]
    except (ProfileError, EscapeError) as exc:
        _fail(str(exc))
        return 2
    # The engine's own agents are found too: `support` is the one this exists for.
    spec, engine_owned = None, False
    for store, owned in ((user_store, False), (engine_store, True)):
        found = [candidate for candidate in store.list() if candidate.name == args.agent]
        if found:
            spec, engine_owned = found[0], owned
            break
    if spec is None:
        known = [candidate.name for store in (user_store, engine_store) for candidate in store.list()]
        _fail(f"unknown agent {args.agent!r}; available: {', '.join(known)}")
        return 2
    tools = None if args.tools is None else [t for t in args.tools.split(",") if t]
    try:
        plan = build_plan(
            spec,
            settings,
            engine_owned=engine_owned,
            agents_path=args.agents_dir or settings.agents_path,
            maps=maps,
            tools=tools,
            extra_note=args.append,
        )
    except EscapeError as exc:
        _fail(str(exc))
        return 2
    if args.format == "nul":
        sys.stdout.buffer.write(render_nul(plan))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(render_text(plan))
    return 0


# --- impi skill ------------------------------------------------------------------


def _library(args: argparse.Namespace):
    settings = _settings()
    root = getattr(args, "skills_dir", None) or settings.resolved_skills_path
    return SkillLibrary(root)


def _manifest_of(args: argparse.Namespace, agent: str) -> Path:
    """The agent's profile, which is where an assignment is recorded."""
    settings = _settings()
    agents_dir = getattr(args, "agents_dir", None) or settings.agents_path
    if not agents_dir:
        raise FileNotFoundError("no agents directory (set AGENTS_PATH)")
    manifest = Path(agents_dir) / "agents" / agent / "agent.yaml"
    if not manifest.is_file():
        raise FileNotFoundError(f"no agent {agent!r} at {manifest}")
    return manifest


def _cmd_skill_list(args: argparse.Namespace) -> int:
    library = _library(args)
    skills = library.list()
    if not skills:
        print(f"no skills in {library.root}")
        return 0
    users = _skill_users(args)
    for skill in skills:
        where = ", ".join(users.get(skill.name, ())) or _dim("unassigned")
        origin = skill.source.describe() if skill.source else "local"
        print(f"{_bold(skill.name):<32} {skill.description[:48]:<50} {where}")
        print(f"{'':<32} {_dim(origin)}")
    return 0


def _skill_users(args: argparse.Namespace) -> dict[str, list[str]]:
    """skill name -> agents that reference it, read from the profiles themselves."""

    settings = _settings()
    agents_dir = getattr(args, "agents_dir", None) or settings.agents_path
    out: dict[str, list[str]] = {}
    if not agents_dir:
        return out
    for manifest in sorted(Path(agents_dir).glob("agents/*/agent.yaml")):
        for name in assigned_skills(manifest):
            out.setdefault(name, []).append(manifest.parent.name)
    return out


def _cmd_skill_show(args: argparse.Namespace) -> int:
    try:
        skill = _library(args).get(args.name)
    except SkillError as exc:
        _fail(str(exc))
        return 2
    print(_bold(skill.name), f"({skill.version})" if skill.version else "")
    print(skill.description)
    print(_dim(f"path:     {skill.path}"))
    if skill.source:
        print(_dim(f"source:   {skill.source.describe()}"))
    if skill.requires_tools:
        print(_dim(f"needs:    {', '.join(skill.requires_tools)}"))
    if skill.tags:
        print(_dim(f"tags:     {', '.join(skill.tags)}"))
    used_by = _skill_users(args).get(skill.name, [])
    print(_dim(f"assigned: {', '.join(used_by) if used_by else 'nobody'}"))
    return 0


def _cmd_skill_install(args: argparse.Namespace) -> int:
    library = _library(args)
    source = args.source
    if args.bundled:
        try:
            source = str(bundled_skill(source))
        except SkillError as exc:
            _fail(str(exc))
            return 2
    try:
        staged = stage(source)
    except SkillError as exc:
        _fail(str(exc))
        return 2
    with staged:
        print(f"{_bold(staged.skill.name)} — {staged.skill.description}")
        print(_dim(f"from {staged.source.describe()}"))
        # A skill's scripts run inside the engine with the agent's tools, so show
        # what is about to land before copying anything.
        for name, size, executable in staged.files():
            mark = _sgr("33", " exec") if executable else ""
            print(f"  {name:<44} {size:>8}B{mark}")
        if staged.skill.requires_tools:
            print(_dim(f"needs tools: {', '.join(staged.skill.requires_tools)}"))
        if not args.yes and not _confirm(f"Install into {library.root}?", True):
            print("cancelled")
            return 1
        try:
            skill = install(library, staged, name=args.name or "", force=args.force)
        except SkillError as exc:
            _fail(str(exc))
            return 2
    _ok(f"installed {skill.name} -> {skill.path}")
    return 0


def _cmd_skill_update(args: argparse.Namespace) -> int:
    library = _library(args)
    try:
        current = library.get(args.name)
    except SkillError as exc:
        _fail(str(exc))
        return 2
    if current.source is None or current.source.kind != "git":
        _fail(f"{args.name} was not installed from a repository — nothing to update")
        return 2
    spec = current.source.location
    if current.source.path:
        spec += f"#{current.source.path}"
    if current.source.ref:
        spec += f"@{current.source.ref}"
    with stage(spec) as staged:
        if staged.source.sha and staged.source.sha == current.source.sha:
            print(f"{args.name} is already at {current.source.sha[:7]}")
            return 0
        print(f"{current.source.sha[:7] or '?'} -> {staged.source.sha[:7]}")
        if not args.yes and not _confirm(f"Update {args.name}?", True):
            print("cancelled")
            return 1
        install(library, staged, name=args.name, force=True)
    _ok(f"updated {args.name}")
    return 0


def _cmd_skill_remove(args: argparse.Namespace) -> int:
    library = _library(args)
    if not library.has(args.name):
        _fail(f"no skill {args.name!r} in {library.root}")
        return 2
    users = _skill_users(args).get(args.name, [])
    if users and not args.force:
        _fail(f"{args.name} is still assigned to: {', '.join(users)} (unassign first, or --force)")
        return 2
    if not args.yes and not _confirm(f"Remove {args.name} from {library.root}?", False):
        print("cancelled")
        return 1
    shutil.rmtree(library.path_of(args.name))
    _ok(f"removed {args.name}")
    return 0


def _cmd_skill_assign(args: argparse.Namespace) -> int:
    library = _library(args)
    try:
        manifest = _manifest_of(args, args.agent)
    except FileNotFoundError as exc:
        _fail(str(exc))
        return 2
    if args.remove:
        changed = unassign_skill(manifest, args.name)
        _ok(f"{args.agent}: removed {args.name}" if changed else f"{args.agent} did not have {args.name}")
        _reload_hint()
        return 0
    try:
        skill = library.get(args.name)
    except SkillError as exc:
        _fail(str(exc))
        return 2
    missing = [t for t in skill.requires_tools if t not in declared_tools(manifest)]
    if missing:
        # Without these the skill installs and then quietly does nothing.
        _fail(f"{args.agent} lacks the tools {args.name} needs: {', '.join(missing)}")
        print(_dim(f"add them to runtime.tools in {manifest}"))
        if not args.yes and not _confirm("Assign anyway?", False):
            return 1
    changed = assign_skill(manifest, skill.name)
    _ok(f"{args.agent}: added {skill.name}" if changed else f"{args.agent} already had {skill.name}")
    _reload_hint()
    return 0


# --- impi mm bootstrap-token ----------------------------------------------------


def _cmd_mm_bootstrap_token(args: argparse.Namespace) -> int:
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password: ")
    if not password:
        _fail("empty password")
        return 2
    try:
        token, user_id = asyncio.run(
            prov.mm_admin_pat(args.url, args.login_id, password)
        )
    except prov.ProvisioningError as exc:
        _fail(str(exc))
        return 2
    print(f"user_id: {user_id}", file=sys.stderr)
    print(token)  # stdout carries only the token: the installer captures it
    return 0


# --- impi provision support -----------------------------------------------------


def _cmd_provision(args: argparse.Namespace) -> int:
    settings = _settings()
    env_file = args.env_file or settings.dotenv_path
    defaults = _prov_defaults(env_file)
    mm_url = args.mm_url or defaults.mattermost_url or settings.mattermost_url
    admin_token = args.admin_token or defaults.admin_token
    if not admin_token:
        _fail("need an admin token (--admin-token or TOOL_CREATE_AGENT_ADMIN_TOKEN)")
        return 2
    try:
        creds = asyncio.run(
            prov.provision_mm_bot(
                mm_url,
                admin_token,
                username=args.username,
                display_name="Impi Support",
                description="impi's built-in agent-builder",
                team=args.team or defaults.team,
            )
        )
    except prov.ProvisioningError as exc:
        _fail(str(exc))
        return 2
    _ok(f"bot @{creds.username} provisioned"
        + (f" (team: {creds.team})" if creds.team else ""))
    updates = {prov.agent_env_key("support"): creds.token}
    if settings.gateway != "mattermost":
        updates[prov.agent_env_key("support", "GATEWAY")] = "mattermost"
    _apply_env(env_file, updates)
    _restart_hint()
    return 0


# --- impi ws add-service ----------------------------------------------------------


def _cmd_ws_add_service(args: argparse.Namespace) -> int:
    settings = _settings()
    return _register_caller(
        args, what="service", token_prefix="WS_SERVICE_TOKEN__",
        agents_prefix="WS_SERVICE_AGENTS__", gateway="ws",
        connect=f"ws://<engine-host>:{settings.ws_port}/ws", env_default=settings.dotenv_path,
    )


# --- impi http add-caller ---------------------------------------------------------


# -- mcp -----------------------------------------------------------------------


def _mcp_library(args: argparse.Namespace) -> McpLibrary:
    settings = _settings()
    root = getattr(args, "agents_dir", None)
    return McpLibrary(Path(root) / MCP_DIR if root else settings.resolved_mcp_path)


def _pairs(entries: list[str], what: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if not sep or not key.strip():
            _fail(f"{what}: {entry!r} is not NAME=VALUE")
            raise SystemExit(2)
        pairs[key.strip()] = value
    return pairs


async def _pin_server(library: McpLibrary, server: McpServer) -> Snapshot:
    """Connect, list the tools, and write the snapshot the engine will advertise."""
    snapshot = await take_snapshot(server, _settings().mcp_values(), transport_factory=default_transport)
    library.save_snapshot(snapshot)
    return snapshot


class _CurrentStderr(logging.StreamHandler):
    """A handler on whatever ``sys.stderr`` is when a line is written."""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


def _audit_to_stderr() -> None:
    """The connections audit on stderr, for a command that uses a person's
    connection: the CLI configures no logging, and an audit line written
    nowhere is no audit. Once, however often it is asked."""
    audit = logging.getLogger(AUDIT_LOGGER)
    audit.setLevel(logging.INFO)
    if not any(isinstance(handler, _CurrentStderr) for handler in audit.handlers):
        audit.addHandler(_CurrentStderr())


class _RefreshRefused(Exception):
    """A refresh with a person's connection that cannot go ahead, in words."""


def _refresh_as_hint(server: str) -> str:
    return f"impi mcp refresh {server} --as <user id>"


async def _owner_at(connections_svc: Connections, provider: str, wanted: str) -> str:
    """The connection owner ``wanted`` names at ``provider``: an owner key as
    the store keeps it (``<gateway>:<user id>``), or a bare user id when one
    connection at the provider is that user's."""
    owners = [account.owner for account in await connections_svc.accounts_at(provider)]
    if wanted in owners:
        return wanted
    if ":" not in wanted:
        matches = [owner for owner in owners if user_of(owner) == wanted]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise _RefreshRefused(f"{wanted} is connected at {provider} on more than one gateway: {', '.join(matches)} — give one of them")
    raise _RefreshRefused(f"{wanted} has no {provider} connection here; connected at {provider}: {', '.join(owners) or 'nobody'}")


async def _pin_server_as(
    store: Store, library: McpLibrary, server: McpServer, wanted: str | None, *, add: bool = False,
) -> Snapshot:
    """Pin a server that lists its tools only to a person, over ``wanted``'s
    stored connection: the token comes through the connections service as a
    call's does (refreshed, and the rotated one written back, by the service
    alone), the grant is audited as the command's, and the server is asked
    for nothing but its tools. The listing replaces the snapshot; with
    ``add`` it joins it — a tool the snapshot lacks is added, one it holds
    with another definition takes the listed one, and the tools this person
    is not listed stay pinned."""
    settings = _settings()
    _audit_to_stderr()
    try:
        accounts = build_connections(settings, store, {}, lambda _agent: None)
    except (ValueError, RuntimeError) as exc:
        raise _RefreshRefused(f"connections: {exc}") from exc
    providers = server.connection_providers()
    if accounts is None:
        raise _RefreshRefused(f"no connection provider is configured (CONNECTION_*__<NAME>); {server.name} needs {', '.join(providers)}")
    connections_svc = accounts.service
    unknown = [p for p in providers if p not in connections_svc.providers]
    if unknown:
        raise _RefreshRefused(f"{server.name} acts as the person at {', '.join(unknown)}, which is not a configured provider")
    if wanted is None:
        lines = []
        for provider in providers:
            owners = [account.owner for account in await connections_svc.accounts_at(provider)]
            lines.append(
                f"connected at {provider}: {', '.join(owners)}" if owners
                else f"nobody is connected at {provider} — connect an account in a direct message with the agent first"
            )
        raise _RefreshRefused(
            f"{server.name} lists its tools only to a person (list_as: person): give --as <user id> — "
            "the person whose connection lists them\n" + "\n".join(lines)
        )
    grants = {}
    for provider in providers:
        owner = await _owner_at(connections_svc, provider, wanted)
        try:
            grants[provider] = await connections_svc.grant(
                owner, provider, via=VIA_COMMAND, purpose=f"snapshot of MCP server {server.name}",
            )
        except NotConnected as exc:
            raise _RefreshRefused(f"{owner} has no {provider} connection here") from exc
        except ProviderUnavailable as exc:
            raise _RefreshRefused(f"{provider} did not answer while the token was renewed; try again in a minute") from exc
        except ConnectionsError as exc:
            raise _RefreshRefused(f"{provider}: {exc}") from exc
    try:
        snapshot = await take_snapshot(
            server, settings.mcp_values(), headers=connection_headers(server, grants), transport_factory=default_transport,
        )
    except McpError as exc:
        if exc.code == REFUSED and exc.status in (401, 403):
            raise _RefreshRefused(
                f"{server.name} refused {wanted}'s {', '.join(providers)} token ({exc.status}); "
                "the connection may have ended — connect again in a direct message with the agent"
            ) from exc
        raise
    held = library.snapshot(server.name) if add else None
    if held is not None:
        listed = {tool.name for tool in snapshot.tools}
        snapshot = Snapshot.taken(
            server.name, (*(tool for tool in held.tools if tool.name not in listed), *snapshot.tools),
            snapshot.taken_at, snapshot.server_info,
        )
    library.save_snapshot(snapshot)
    return snapshot


def _print_tools(server: McpServer, snapshot: Snapshot) -> None:
    """The pinned tools, each with what the server says of it and whether a
    person confirms a call."""
    for tool in snapshot.tools:
        marks = []
        if destructive(tool):
            marks.append("⚠ destructive")
        if file_arguments(tool):
            marks.append(f"takes a file ({', '.join(_visible(name) for name in file_arguments(tool))})")
        if requires_confirmation(server, tool):
            marks.append("needs confirmation")
        hint = f"  {', '.join(marks)}" if marks else ""
        print(f"  {_visible(mcp_tool_name(snapshot.server, tool.name))}{hint}")
        if tool.description:
            # Its first line, cut at a line feed alone: any other break a server wrote is written out.
            print(f"      {_visible(tool.description.split(chr(10))[0][:110])}")


# What a server wrote is printed for a person to read in a terminal, and a
# terminal obeys what it is sent: a backspace moves the cursor back over what
# was printed, an escape sequence hides text or recolours it, a bidi mark
# reorders it, a line separator starts a line the server wrote the start of.
# And what the reader cannot see still reaches the model: a variation
# selector or a filler carries text nobody reviewed. Characters of these
# kinds are shown as their escapes instead.
_HIDDEN_KINDS = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})
_HIDDEN_CHARS = frozenset(
    [*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0), *range(0x180B, 0x1810), 0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0]
)


def _visible(text: str) -> str:
    """``text`` with every control, format, private-use and unassigned
    character and every invisible mark written out (``\\x1b``, ``\\u202e``):
    what reaches the terminal is what is read. A line break is one of them —
    split a text of several lines first (``_visible_lines``)."""
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if unicodedata.category(ch) in _HIDDEN_KINDS or ord(ch) in _HIDDEN_CHARS else ch
        for ch in text
    )


def _visible_lines(text: str) -> str:
    """``_visible`` for a text whose line feeds are its own — an error that
    quotes what a server answered."""
    return "\n".join(_visible(line) for line in text.split("\n"))


def _print_confirmed(server: McpServer, snapshot: Snapshot) -> None:
    """How many of the pinned tools a person confirms, and how to say otherwise."""
    confirmed = sum(requires_confirmation(server, tool) for tool in snapshot.tools)
    if confirmed and not server.trusted:
        print(
            f"{confirmed} of {len(snapshot.tools)} tools need a person's confirmation before they run "
            f"(an untrusted server's own hints do not decide); name the ones that may run "
            f"unconfirmed in `safe:` of {server.name}.yaml or with --safe PATTERN"
        )
    elif confirmed:
        print(f"{confirmed} of {len(snapshot.tools)} tools need a person's confirmation before they run")


def _cmd_mcp_list(args: argparse.Namespace) -> int:
    library = _mcp_library(args)
    servers = library.list()
    if not servers:
        print(f"no MCP servers declared under {library.root}")
        return 0
    for server in servers:
        snapshot = library.snapshot(server.name)
        where = server.url or f"{server.command} {' '.join(server.args)}".strip()
        pinned = f"{len(snapshot.tools)} tools pinned {snapshot.taken_at}" if snapshot else "UNPINNED"
        print(f"{server.name}  [{server.trust}]  {where}  — {pinned}")
    return 0


def _cmd_mcp_show(args: argparse.Namespace) -> int:
    library = _mcp_library(args)
    server = library.get(args.name)
    if server is None:
        _fail(f"no MCP server {args.name!r} under {library.root}")
        return 2
    snapshot = library.snapshot(server.name)
    print(f"{server.name}  [{server.trust}]  {server.url or server.command}")
    if server.confirm:
        print(f"  confirm: {', '.join(server.confirm)}")
    if server.safe:
        print(f"  safe: {', '.join(server.safe)}")
    if server.allow:
        print(f"  allow: {', '.join(server.allow)}")
    if server.relist_after:
        print(f"  relist_after: {', '.join(server.relist_after)}")
    if snapshot is None:
        command = _refresh_as_hint(server.name) if server.listed_by_person else "impi mcp refresh"
        print(f"  no snapshot: run `{command}` to pin its tools")
        return 0
    print(f"  {len(snapshot.tools)} tools pinned {snapshot.taken_at} ({snapshot.digest[:12]})")
    _print_tools(server, snapshot)
    _print_confirmed(server, snapshot)
    return 0


def _cmd_mcp_add(args: argparse.Namespace) -> int:
    library = _mcp_library(args)
    if library.get(args.name) is not None and not args.force:
        _fail(f"MCP server {args.name!r} exists; --force replaces it")
        return 2
    if bool(args.url) == bool(args.command):
        _fail("give either --url or --command")
        return 2
    command, *cmd_args = shlex.split(args.command) if args.command else [""]
    try:
        server = server_from_yaml(
            args.name,
            {
                "url": args.url or "", "headers": _pairs(args.header, "--header"),
                "command": command, "args": cmd_args, "env": _pairs(args.env, "--env"),
                "trust": TRUST_TRUSTED if args.trusted else TRUST_UNTRUSTED,
                "confirm": args.confirm, "safe": args.safe, "description": args.description,
                **({"timeout": args.timeout} if args.timeout is not None else {}),
                **({"list_as": args.list_as} if args.list_as else {}),
            },
        )
        if server.listed_by_person:
            # Nothing to connect with yet: the snapshot is a person's to take.
            path = library.write(server)
            kept = library.snapshot(server.name)
            if kept is not None:
                # --force over a server already pinned: its snapshot stands, and
                # the engine advertises it, until a person's re-pin replaces it.
                print(
                    f"declared {server.name} ({server.trust}) in {path}; it lists its tools only to a person — "
                    f"its earlier snapshot ({len(kept.tools)} tools, {kept.taken_at}) is kept until "
                    f"`{_refresh_as_hint(server.name)}` replaces it; restart the engine for the new entry"
                )
                return 0
            print(
                f"declared {server.name} ({server.trust}) in {path}; it lists its tools only to a person, so "
                f"nothing is pinned yet — take its snapshot with `{_refresh_as_hint(server.name)}`, then "
                "restart the engine: its tools appear at the first start after the first snapshot"
            )
            return 0
        snapshot = asyncio.run(_pin_server(library, server))
    except (McpConfigError, McpError) as exc:
        _fail(_visible_lines(str(exc)))
        return 1
    path = library.write(server)
    print(f"declared {server.name} ({server.trust}) in {path}; {len(snapshot.tools)} tools pinned:")
    _print_tools(server, snapshot)
    _print_confirmed(server, snapshot)
    print(f"name them in an agent's runtime.tools: mcp__{server.name}__* or one at a time")
    return 0


def _cmd_mcp_refresh(args: argparse.Namespace) -> int:
    library = _mcp_library(args)
    server = library.get(args.name)
    if server is None:
        _fail(f"no MCP server {args.name!r} under {library.root}")
        return 2
    wanted = getattr(args, "as_owner", None)
    add = bool(getattr(args, "add", False))
    if add and wanted is None:
        _fail("--add goes with --as <user id>: that person's listing joins the snapshot instead of replacing it")
        return 2
    if wanted is not None and not server.listed_by_person:
        _fail(
            f"--as is for a server that lists its tools only to a person (list_as: person); {server.name} "
            "is listed with its own headers — refresh it without --as"
        )
        return 2
    before = library.snapshot(server.name)
    try:
        if server.listed_by_person:
            snapshot = _with_store(lambda store: _pin_server_as(store, library, server, wanted, add=add))
        else:
            snapshot = asyncio.run(_pin_server(library, server))
    except _RefreshRefused as exc:
        _fail(_visible_lines(str(exc)))
        return 1
    except (McpConfigError, McpError) as exc:
        _fail(_visible_lines(str(exc)))
        return 1
    changed = before is None or before.digest != snapshot.digest
    print(f"{server.name}: {len(snapshot.tools)} tools pinned" + (" (changed)" if changed else " (unchanged)"))
    if add and before is not None:
        # What this listing brought is what there is to read; the rest stood before.
        was = {tool.name: tool.to_wire() for tool in before.tools}
        brought = tuple(tool for tool in snapshot.tools if was.get(tool.name) != tool.to_wire())
        new = sum(tool.name not in was for tool in brought)
        print(f"added {new}, {len(brought) - new} with another definition than was pinned; the other tools stay pinned")
        _print_tools(server, replace(snapshot, tools=brought))
    else:
        _print_tools(server, snapshot)
    _print_confirmed(server, snapshot)
    return 0


def _cmd_mcp_remove(args: argparse.Namespace) -> int:
    library = _mcp_library(args)
    if not library.remove(args.name):
        _fail(f"no MCP server {args.name!r} under {library.root}")
        return 2
    print(f"removed {args.name}; agents naming mcp__{args.name}__… lose those tools at the next start")
    return 0


def _cmd_http_add_caller(args: argparse.Namespace) -> int:
    settings = _settings()
    return _register_caller(
        args, what="caller", token_prefix="HTTP_CALLER_TOKEN__",
        agents_prefix="HTTP_CALLER_AGENTS__", gateway="http",
        connect=f"http://<engine-host>:{settings.http_port}/v1", env_default=settings.dotenv_path,
    )


def _register_caller(
    args: argparse.Namespace, *, what: str, token_prefix: str, agents_prefix: str,
    gateway: str, connect: str, env_default: str,
) -> int:
    """A program allowed on a hub: a generated bearer token under its name, and
    optionally the agents it may address. One shape for the ws and http hubs."""
    env_file = args.env_file or env_default
    name = args.name.strip().lower()
    if not prov.AGENT_NAME_RE.match(name):
        _fail(f"invalid {what} name {name!r}: lowercase letters, digits, hyphens")
        return 2
    suffix = name.upper().replace("-", "_")
    token = secrets.token_hex(24)
    updates = {f"{token_prefix}{suffix}": token}
    if args.agents is not None:
        updates[f"{agents_prefix}{suffix}"] = args.agents
    _apply_env(env_file, updates)
    allowed = args.agents if args.agents is not None else f"all {gateway} agents"
    print(f"{what} {_bold(name)} registered (agents: {allowed})")
    print(f"connect: {connect}")
    print(f"token  : {token}")
    print(_dim(f"shown only once — store it in the {what}'s config now"))
    print(_dim(f"restart the engine so the hub picks the {what} up"))
    return 0


# --- impi connections key --------------------------------------------------------


def _cmd_connections_key(args: argparse.Namespace) -> int:
    """A new sealing key, put first in CONNECTIONS_KEYS: it seals from the next
    start on, and the keys after it still open what they sealed — nobody has to
    connect again. An old key is dropped by hand once nothing sealed with it is
    left (a refresh reseals under the first key)."""
    settings = _settings()
    env_file = args.env_file or settings.dotenv_path
    # The Fernet key format (crucible.connections.sealing): 32 random bytes,
    # url-safe base64. Made here so the CLI needs no cryptography to make one.
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    keys = (key, *settings.sealing_keys())
    prov.set_env_key(env_file, "CONNECTIONS_KEYS", ",".join(keys))
    _ok(f"CONNECTIONS_KEYS -> {env_file} (a new key first, {len(keys) - 1} older kept after it)")
    print(_dim("restart the engine so it seals with the new key"))
    return 0


# --- impi health ----------------------------------------------------------------


def _cmd_health(args: argparse.Namespace) -> int:
    settings = _settings()
    failures = 0
    url = settings.mattermost_url.rstrip("/") + "/api/v4/system/ping"
    try:
        resp = httpx.get(url, timeout=10.0)
        if resp.status_code == 200:
            _ok(f"Mattermost reachable: {settings.mattermost_url}")
        else:
            _fail(f"Mattermost ping HTTP {resp.status_code}: {settings.mattermost_url}")
            failures += 1
    except httpx.HTTPError as exc:
        _fail(f"Mattermost unreachable ({settings.mattermost_url}): {exc}")
        failures += 1
    # The agents as the engine sees them — the same selection, the same
    # gateways (deployment_report), so health says what the engine does.
    specs: list[AgentSpec] = []
    engine_names: set[str] = set()
    profile_error = ""
    try:
        user_store, engine_store = open_profile_stores(settings, _library(args))
        engine_names = {spec.name for spec in engine_store.list()}
        specs = select_specs(settings, user_store, engine_store)
    except ProfileError as exc:
        profile_error = str(exc)
    configs = {spec.name: resolve_gateway(settings, spec.name) for spec in specs}
    if needs_receiver(configs.values()) and settings.integrations.enabled:
        # The receiver's secret: without it, anything that reaches the port can
        # click a card or submit a form as any user it names.
        if settings.integrations_secret:
            _ok(
                "receiver secret set; a slash command's URL is "
                f"{settings.integrations.command_url('<agent>')}"
            )
        else:
            _fail(
                "receiver secret missing (INTEGRATIONS_SECRET): the engine mints one on "
                "its next start — then re-register slash commands under "
                "<INTEGRATIONS_PUBLIC_URL>/<secret>/command/<agent> (docs/commands.md)"
            )
            failures += 1
    agents_dir = Path(settings.agents_path) / "agents" if settings.agents_path else None
    if agents_dir and agents_dir.is_dir():
        count = len(list(agents_dir.glob("*/agent.yaml")))
        _ok(f"agents dir: {agents_dir} ({count} profile(s))")
        if profile_error and count:  # an empty directory is not a broken one
            _fail(f"profiles: {profile_error}")
            failures += 1
        # How each agent is confined, and who can read its neighbours'
        # environments — the lines the engine logs at startup, so an operator
        # can ask without a restart.
        by_name = {spec.name: spec for spec in specs}
        scopes = AgentProcessScopes(
            by_name.get, default_level=settings.runtime_confinement,
            unconfined_by_default=frozenset(engine_names),
            network_ports=settings.confined_network_ports(),
        )
        abi = landlock_abi()
        mechanism = settings.confinement_mechanism()
        gvisor = GVisorState.of(mechanism) if isinstance(mechanism, GVisor) else None
        line, shared_warning = confinement_report(
            specs, configs, engine_names, level_for=scopes.level_for, abi=abi,
            in_process=lambda name: not settings.agent_host_for(name)[0], gvisor=gvisor,
        )
        if gvisor is not None and gvisor.refusal is not None:
            _fail(line)
            failures += 1
        else:
            (_ok if abi or gvisor is not None else _warn)(line)
        if shared_warning:
            _warn(shared_warning)
        if inside_gvisor():
            _warn(INSIDE_GVISOR_WARNING)
        if gvisor is not None:
            if gvisor.refusal is None:  # no sandbox, no network of one to describe
                (_ok if gvisor.own_network else _warn)(
                    gvisor_network_line(gvisor, settings.confined_network_ports())
                )
        else:
            network = network_line(settings.confined_network_ports(), abi)
            (_warn if 0 < abi < NET_ABI else _ok)(network)
        shared = shared_dirs_line(specs, settings.resolved_shared_dirs_root)
        if shared:
            _ok(shared)
        fallback_line, fallback_warnings = fallback_lines(
            specs, configs, in_container=lambda name: bool(settings.agent_host_for(name)[0]),
        )
        if fallback_line:
            _ok(fallback_line)
        for fallback_warning in fallback_warnings:
            _warn(fallback_warning)
        acp_lines, acp_warnings = acp_runtime_reports(settings, specs, join_running_turns=settings.join_running_turns)
        for acp_line in acp_lines:
            _ok(acp_line)
        for acp_warning in acp_warnings:
            _warn(acp_warning)
        ext_root = Path(settings.agents_path) / "_extensions"
        present, enabled = agents_dir_extensions(ext_root, settings.runtime_extension_names())
        if present:
            _ok(f"extensions in {ext_root}: {', '.join(present)}; enabled (RUNTIME_EXTENSIONS): "
                f"{', '.join(enabled) or 'none'}")
        try:
            report = connections_report(
                settings, settings.connection_providers(), configs,
                tools_on=settings.tools.enabled, widgets_on=settings.integrations.enabled,
            )
        except ValueError as exc:
            _fail(f"connections: {exc}")
            failures += 1
        else:
            if report.line:
                _ok(report.line)
            for error in report.errors:
                _fail(error)
            failures += len(report.errors)
            for warning in report.warnings:
                _warn(warning)
    else:
        _fail(f"agents dir missing: {agents_dir or '(AGENTS_PATH unset)'}")
        failures += 1
    return 1 if failures else 0


# --- parser ----------------------------------------------------------------------



# --- tasks -------------------------------------------------------------------


def _store() -> Store:
    settings = _settings()
    return open_store(
        settings.store_backend, name=settings.resolved_db_name, url=settings.db_url,
        prefix=settings.db_collection_prefix,
    )


def _admin(store):
    settings = _settings()
    return TaskAdmin(
        store, store,
        default_timezone=settings.scheduler.timezone,
        max_per_agent=settings.scheduler.max_tasks_per_agent,
    )


def _with_store[T](work: Callable[[Store], Awaitable[T]]) -> T:
    """Open the engine's inventory, do one thing, close it. The CLI runs in its
    own container: it may read and edit rows, but it never fires a run — it has
    no gateways to answer through.

    Everything goes through this, so every command speaks to the store through
    the port. A command that reached for a concrete class instead would open a
    SQLite file on a deployment that keeps its inventory elsewhere, and report
    an empty stand with a zero exit code."""
    async def run() -> T:
        store = _store()
        try:
            return await work(store)
        finally:
            await store.close()

    return asyncio.run(run())


async def _find_task(store: Store, wanted: str):
    found = await store.get_task(wanted)
    if found is not None:
        return found
    matches = [t for t in await store.list_tasks() if t.name == wanted]
    if len(matches) > 1:
        raise TaskError(
            f"{wanted!r} is the name of {len(matches)} tasks — use the id: "
            + ", ".join(t.id for t in matches)
        )
    if not matches:
        raise TaskError(f"no task {wanted!r}")
    return matches[0]


def _task_rows(tasks) -> list[tuple[str, ...]]:
    return [
        (
            task.name, task.id, task.agent, task.trigger_spec,
            local_time(from_iso(task.next_run_at), task.timezone) or "—",
            task.state, task.last_status or "never run",
        )
        for task in tasks
    ]


def _print_table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    """Columns sized to their content: a zone name like Europe/Belgrade is
    longer than any fixed width worth guessing at."""
    widths = [max(len(cell) for cell in column) for column in zip(header, *rows, strict=True)]
    print(_dim("  ".join(cell.ljust(width) for cell, width in zip(header, widths, strict=True))))
    for row in rows:
        line = "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        print(line.replace(row[0], _bold(row[0]), 1))


def _cmd_task_list(args: argparse.Namespace) -> int:
    async def work(store: Store) -> int:
        tasks = await store.list_tasks(getattr(args, "agent", None))
        if not tasks:
            print("no scheduled tasks")
            return 0
        _print_table(
            ("NAME", "ID", "AGENT", "SCHEDULE", "NEXT RUN", "STATE", "LAST"),
            _task_rows(tasks),
        )
        return 0

    return _with_store(work)


def _cmd_task_show(args: argparse.Namespace) -> int:
    async def work(store: Store) -> int:
        task = await _find_task(store, args.task)
        print(f"{_bold(task.name)}  {_dim(task.id)}")
        print(f"  agent        {task.agent}")
        print(f"  schedule     {task.trigger_spec}  ({task.timezone or 'UTC'})")
        print(f"  mode         {task.mode}")
        if task.watch_key:
            until = local_time(from_iso(task.expires_at or None), task.timezone) or "—"
            print(f"  watching     {task.watch_key}  until {until}")
        print(f"  state        {task.state}")
        print(f"  next run     {local_time(from_iso(task.next_run_at), task.timezone) or '—'}")
        last = local_time(from_iso(task.last_run_at), task.timezone) or "—"
        print(f"  last run     {last}{'  ' + task.last_status if task.last_status else ''}")
        print(f"  runs/missed  {task.run_count}/{task.miss_count}"
              f"  failures in a row: {task.consecutive_failures}")
        print(f"  on missed    {task.on_missed}    notify: {task.notify}")
        print(f"  conversation {task.conversation_id} ({task.kind})")
        print(f"  prompt       {task.prompt}")
        return 0

    return _with_store(work)


def _cmd_task_runs(args: argparse.Namespace) -> int:
    async def work(store: Store) -> int:
        task = await _find_task(store, args.task)
        runs = await store.list_runs(task.id, limit=args.limit)
        if not runs:
            print(f"{task.name} has not run yet")
            return 0
        _print_table(
            ("SCHEDULED FOR", "STATUS", "TOOK", "WHY"),
            [
                (
                    # In the task's own zone, the way every other surface prints
                    # a moment — this is a person reading their own schedule.
                    local_time(from_iso(run.scheduled_at), task.timezone),
                    run.status,
                    f"{run.duration_ms / 1000:.1f}s" if run.duration_ms else "—",
                    run.detail or "",
                )
                for run in runs
            ],
        )
        return 0

    return _with_store(work)


def _cmd_task_add(args: argparse.Namespace) -> int:
    async def work(store) -> int:
        sessions = await store.list(args.agent)
        chosen = next(
            (s for s in sessions if s.conversation_id == args.conversation), None
        )
        if chosen is None:
            known = ", ".join(s.conversation_id for s in sessions) or "none yet"
            print(
                f"✘ {args.agent} has no conversation {args.conversation!r} "
                f"(known: {known})\n"
                "  A task belongs to a conversation — talk to the agent there first, "
                "or ask it to schedule the task itself.",
                file=sys.stderr,
            )
            return 1
        view = await _admin(store).schedule_in(
            args.agent, channel_id=chosen.channel_id,
            conversation_id=chosen.conversation_id, kind=chosen.kind,
            name=args.name, prompt=args.prompt, schedule=args.schedule,
            mode=args.mode, timezone=args.tz or "", notify=args.notify,
            on_missed=args.on_missed,
        )
        print(f"✔ {view.name} ({view.id}) — next: {view.next_run}")
        for moment in view.upcoming[1:]:
            print(f"    then {moment}")
        return 0

    return _with_store(work)


def _cmd_task_rm(args: argparse.Namespace) -> int:
    async def work(store) -> int:
        task = await _find_task(store, args.task)
        if not args.yes and not _confirm(f"Delete task {task.name} ({task.id})?"):
            return 1
        await _admin(store).cancel(task.agent, task.id)
        print(f"✔ {task.name} deleted, with its run history")
        return 0

    return _with_store(work)


def _cmd_task_pause(args: argparse.Namespace) -> int:
    paused = args.task_command == "pause"

    async def work(store) -> int:
        task = await _find_task(store, args.task)
        view = await _admin(store).set_paused(task.agent, task.id, paused)
        print(f"✔ {view.name} {'paused' if paused else 'resumed'}"
              + (f" — next: {view.next_run}" if not paused else ""))
        return 0

    return _with_store(work)


def _cmd_task_run_now(args: argparse.Namespace) -> int:
    async def work(store: Store) -> int:
        task = await _find_task(store, args.task)
        # Only ever a request: the engine owns the gateways, so it does the
        # running. This just brings the next occurrence forward.
        if not await store.request_run_now(task.id, now=to_iso(utc_now()) or ""):
            print(f"✘ {task.name} is paused or already running", file=sys.stderr)
            return 1
        print(f"✔ {task.name} is due now — the engine picks it up within a tick")
        return 0

    return _with_store(work)


def _cmd_task_status(args: argparse.Namespace) -> int:
    settings = _settings()

    async def work(store: Store) -> int:
        verdict, detail = liveness(
            await store.read_heartbeat(), now=utc_now(),
            enabled=settings.scheduler.enabled,
        )
        mark = "✔" if verdict == ALIVE else "✘"
        print(f"{mark} scheduler {verdict}: {detail}")
        return 0 if verdict in (ALIVE, "absent") else 1

    return _with_store(work)


# --- impi sessions ------------------------------------------------------------


def _memory_forgetter(settings: ImpiSettings, store: Store) -> ForgetMemory:
    """How this deployment's runtimes forget a conversation — by the agent's
    profile, read as the engine reads it. Profiles that cannot be read are
    said and leave every conversation to be forgotten as files here: a
    broken agent.yaml must not keep a conversation from being deleted."""
    try:
        user_store, engine_store = open_profile_stores(settings, SkillLibrary(settings.resolved_skills_path))
        profiles: CompositeProfileStore | None = CompositeProfileStore([user_store, engine_store])
    except ProfileError as exc:
        _warn(
            f"the agents' profiles cannot be read ({exc}); a conversation's memory is forgotten as files "
            "here — not in the home of an agent on another runtime than pi, nor in an agent's own container"
        )
        profiles = None

    def spec_of(agent: str) -> AgentSpec | None:
        if profiles is None:
            return None
        try:
            return profiles.get(agent)
        except ProfileError:
            return None

    return memory_forgetter(settings, spec_of=spec_of, session_notes=store)


async def _sessions_list(settings: ImpiSettings, store: Store, args: argparse.Namespace) -> None:
    await sessions_cli.cmd_list(settings, store, args, kept_elsewhere=kept_elsewhere_lookup(settings))


async def _sessions_delete(settings: ImpiSettings, store: Store, args: argparse.Namespace) -> int:
    return await sessions_cli.cmd_delete(
        settings, store, args, forget=_memory_forgetter(settings, store), kept_elsewhere=kept_elsewhere_lookup(settings),
    )


async def _sessions_purge_idle(settings: ImpiSettings, store: Store, args: argparse.Namespace) -> None:
    await sessions_cli.cmd_purge_idle(settings, store, args, forget=_memory_forgetter(settings, store))


# --- impi runtime login --------------------------------------------------------


def _cmd_runtime_login(args: argparse.Namespace) -> int:
    """Sign one agent in by hand, where its runtime keeps a login of its own.
    Replaces this process with the runtime's login flow (a TTY, and a browser
    on the operator's side), so the deployment's wrapper runs it as
    `compose run --rm impi impi runtime login <agent>`."""
    settings = _settings()
    try:
        user_store, engine_store = open_profile_stores(settings, SkillLibrary(settings.resolved_skills_path))
        spec = CompositeProfileStore([user_store, engine_store]).get(args.agent)
    except ProfileError as exc:
        _fail(str(exc))
        return 2
    kind = spec.runtime or settings.default_runtime
    if kind == RUNTIME_PI:
        _fail(
            f"{spec.name} runs on {kind}; pi signs in once for every agent, with /login in its own TUI "
            "(`impi login` in a deployment, `pi` in a checkout)"
        )
        return 2
    argv, env, home = login_command(settings, spec.name, kind)
    print(_dim(f"signing {spec.name} in: the login is kept in {home} and reaches no other agent"))
    sys.stdout.flush()
    os.execvpe(argv[0], argv, env)


def _cmd_sessions(args: argparse.Namespace) -> int:
    """Conversation memory, on the database this engine actually writes.

    The library ships the same three commands as `python -m crucible.sessions_cli`,
    but that entry point resolves the inventory with crucible's own default
    filename — pointed at an impi deployment it opens a file nobody writes and
    reports an empty stand. Here the path comes from impi's settings, the same
    ones the engine boots with."""
    async def work(store: Store) -> int:
        return await args.run(_settings(), store, args) or 0

    return _with_store(work)


def _cmd_store_migrate(args: argparse.Namespace) -> int:
    """Move the inventory's tables to a revision, on the database this engine
    actually writes. The engine brings them to the newest on its own when it
    first uses the store; this is for doing it ahead of a rollout, or for going
    back before running an older version."""
    async def work(store: Store) -> int:
        if not isinstance(store, SchemaRevisions):
            _fail(
                f"the {_settings().store_backend} inventory has no schema revisions: "
                "it brings itself up to date when the engine opens it"
            )
            return 1
        if args.to is not None and await store.revision_is_behind(args.to) and not args.yes:
            # Back is a revision's downgrade: the tables and columns the later
            # ones made go, and their rows with them; base drops everything.
            at = await store.schema_revision()
            if not _confirm(f"Move the inventory from revision {at} back to {args.to}? "
                            "What the later revisions made is dropped, rows and all.", False):
                print("cancelled")
                return 1
        try:
            before, after = await store.migrate_schema(args.to)
        except ValueError as exc:
            _fail(str(exc))
            return 1
        if before == after:
            _ok(f"inventory schema at revision {after}; nothing to do")
        else:
            _ok(f"inventory schema moved from revision {before} to {after}")
        return 0

    return _with_store(work)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="impi", description="impi engine companion CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    agent = sub.add_parser("agent", help="manage agent profiles and their bots")
    agent_sub = agent.add_subparsers(dest="agent_command", required=True)

    add = agent_sub.add_parser("add", help="create an agent: bot + profile + .env")
    add.add_argument("--name", help="agent slug (lowercase, digits, hyphens)")
    add.add_argument("--role", help="one-line role")
    add.add_argument("--display-name")
    add.add_argument("--description")
    add.add_argument("--gateway", choices=["mattermost", "slack", "ws", "http"])
    add.add_argument("--mm-url", help="Mattermost base URL (default: MATTERMOST_URL)")
    add.add_argument("--admin-token", help="MM system-admin PAT (auto bot creation)")
    add.add_argument("--bot-token", help="existing bot token (skip auto creation)")
    add.add_argument("--slack-bot-token")
    add.add_argument("--slack-app-token")
    add.add_argument("--team", help="MM team for the new bot (default: first team)")
    add.add_argument("--agents-dir", help="profiles directory (default: AGENTS_PATH)")
    add.add_argument("--env-file", help="target .env (default: DOTENV_PATH)")
    add.add_argument(
        "--runtime", choices=list(RUNTIME_KINDS),
        help="the runtime the agent runs on (runtime.kind; default: the deployment's DEFAULT_RUNTIME)",
    )
    add.add_argument("--yes", action="store_true", help="non-interactive")
    add.set_defaults(func=_cmd_agent_add)

    lst = agent_sub.add_parser("list", help="list profiles and token status")
    lst.add_argument("--agents-dir")
    lst.set_defaults(func=_cmd_agent_list)

    render = agent_sub.add_parser(
        "render",
        help="write the compose file and Dockerfiles for per-agent containers",
    )
    render.add_argument("--agents-dir")
    render.add_argument("--conf-dir", help="where to write (default: beside the .env)")
    render.add_argument(
        "--with-vault", action="store_true", help="this deployment runs the secret store"
    )
    render.add_argument(
        "--with-browser", action="store_true", help="this deployment runs the browser"
    )
    render.add_argument(
        "--rootless",
        action="store_true",
        help="rootless podman: map the operator's user into each agent container, "
        "as the engine's own overlay does",
    )
    render.set_defaults(func=_cmd_agent_render)

    argv = agent_sub.add_parser(
        "argv",
        help="how to start this agent's pi by hand: working directory, env, arguments",
    )
    argv.add_argument("agent")
    argv.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="FROM=TO",
        help="rewrite a path prefix of this container into the host's; repeatable",
    )
    argv.add_argument("--tools", help="replace the profile's allowlist for this run (CSV; empty = none)")
    argv.add_argument("--append", default="", help="extra system-prompt text")
    argv.add_argument("--format", choices=("text", "nul"), default="text")
    argv.add_argument("--agents-dir")
    argv.add_argument("--skills-dir")
    argv.set_defaults(func=_cmd_agent_argv)

    skill = sub.add_parser("skill", help="the shared skill library")
    skill_sub = skill.add_subparsers(dest="skill_command", required=True)
    for name, help_text, handler in (
        ("list", "list installed skills and who uses them", _cmd_skill_list),
        ("show", "one skill in detail", _cmd_skill_show),
        ("install", "install a skill from a directory or a repository", _cmd_skill_install),
        ("update", "re-fetch a skill from its source", _cmd_skill_update),
        ("remove", "delete a skill from the library", _cmd_skill_remove),
        ("assign", "give a skill to an agent (or take it away)", _cmd_skill_assign),
    ):
        cmd = skill_sub.add_parser(name, help=help_text)
        cmd.add_argument("--skills-dir", help="skill library (default: SKILLS_PATH)")
        cmd.add_argument("--agents-dir", help="profiles directory (default: AGENTS_PATH)")
        if name == "install":
            cmd.add_argument(
                "source",
                help="a directory, owner/repo[/path][@ref], a git URL[#path][@ref], "
                "or — with --bundled — the name of a skill that ships with impi",
            )
            cmd.add_argument("--name", help="install under this name (default: the skill's own)")
            cmd.add_argument("--force", action="store_true", help="overwrite an installed skill")
            cmd.add_argument(
                "--bundled",
                action="store_true",
                help="read SOURCE as the name of a skill that ships with impi",
            )
        elif name == "assign":
            cmd.add_argument("name", help="skill name")
            cmd.add_argument("agent", help="agent name")
            cmd.add_argument("--remove", action="store_true", help="unassign instead")
        elif name != "list":
            cmd.add_argument("name", help="skill name")
        if name in ("install", "update", "remove", "assign"):
            cmd.add_argument("--yes", action="store_true", help="don't ask")
        if name == "remove":
            cmd.add_argument("--force", action="store_true", help="remove even if assigned")
        cmd.set_defaults(func=handler)

    mcp = sub.add_parser("mcp", help="MCP servers whose tools agents may name")
    mcp_sub = mcp.add_subparsers(dest="mcp_command", required=True)
    for name, help_text, handler in (
        ("list", "every declared server, its trust and how many tools are pinned", _cmd_mcp_list),
        ("show", "one server's pinned tools", _cmd_mcp_show),
        ("add", "declare a server and pin its tools (connects to it)", _cmd_mcp_add),
        ("refresh", "connect again and pin the server's tools as they are now", _cmd_mcp_refresh),
        ("remove", "forget a server and its snapshot", _cmd_mcp_remove),
    ):
        cmd = mcp_sub.add_parser(name, help=help_text)
        cmd.add_argument("--agents-dir", help="profiles directory (default: AGENTS_PATH)")
        if name != "list":
            cmd.add_argument("name", help="server name (lowercase letters, digits, _ -)")
        if name == "refresh":
            cmd.add_argument(
                "--as", dest="as_owner", metavar="USER_ID",
                help="for a server that lists its tools only to a person (list_as: person): the person "
                "whose stored connection lists them — a user id, or <gateway>:<user id>",
            )
            cmd.add_argument(
                "--add", action="store_true",
                help="with --as: that person's listing joins the snapshot instead of replacing it — the tools "
                "they are not listed stay pinned",
            )
        if name == "add":
            cmd.add_argument("--url", help="streamable HTTP endpoint")
            cmd.add_argument(
                "--header", action="append", default=[], metavar="NAME=VALUE",
                help="a request header; ${VAR} is read from the engine's environment, "
                "${connection:<provider>} becomes the person's token at that provider",
            )
            cmd.add_argument("--command", help="a stdio server: the command line to start it")
            cmd.add_argument(
                "--env", action="append", default=[], metavar="NAME=VALUE",
                help="an environment variable for a stdio server; ${VAR} as above",
            )
            cmd.add_argument(
                "--trusted", action="store_true",
                help="take the server's tool definitions as they come; the default pins them "
                "and withdraws the tools when they change",
            )
            cmd.add_argument(
                "--confirm", action="append", default=[], metavar="PATTERN",
                help="tool names (patterns with *) a person must confirm before they run",
            )
            cmd.add_argument(
                "--safe", action="append", default=[], metavar="PATTERN",
                help="tool names (patterns with *) you reviewed and let run unconfirmed; "
                "every other tool of an untrusted server is confirmed",
            )
            cmd.add_argument("--description", default="", help="what the server offers, in a sentence")
            cmd.add_argument(
                "--timeout", type=float, metavar="SECONDS",
                help=f"how long one call to this server may take (default {CALL_TIMEOUT_S:.0f})",
            )
            cmd.add_argument(
                "--list-as", choices=LIST_AS_VALUES,
                help="the server lists its tools only to a person (an https server whose --header carries "
                "${connection:<provider>}): declared without a snapshot, which `refresh --as` takes",
            )
            cmd.add_argument("--force", action="store_true", help="replace a server of that name")
        cmd.set_defaults(func=handler)

    task = sub.add_parser("task", help="scheduled and recurring work")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    for name, help_text, handler in (
        ("list", "every scheduled task and when it next runs", _cmd_task_list),
        ("show", "one task in detail", _cmd_task_show),
        ("runs", "what happened on the last runs, and why", _cmd_task_runs),
        ("add", "schedule a task in a conversation the agent already has", _cmd_task_add),
        ("rm", "delete a task and its run history", _cmd_task_rm),
        ("pause", "stop a task from running", _cmd_task_pause),
        ("resume", "let a paused task run again, on its original rhythm", _cmd_task_pause),
        ("run-now", "ask the engine to run a task at once", _cmd_task_run_now),
        ("status", "is the scheduler alive, and what does it wake for next", _cmd_task_status),
    ):
        cmd = task_sub.add_parser(name, help=help_text)
        if name == "list":
            cmd.add_argument("--agent", help="only this agent's tasks")
        elif name == "add":
            cmd.add_argument("--agent", required=True)
            cmd.add_argument(
                "--conversation", required=True,
                help="conversation id the task belongs to (see `impi task list`)",
            )
            cmd.add_argument("--name", required=True, help="short name, unique within the conversation")
            cmd.add_argument("--prompt", required=True, help="what the agent should do")
            cmd.add_argument(
                "--schedule", required=True,
                help="'in 2h', '2026-08-09T09:00', 'every 15m' or '0 9 * * 1-5'",
            )
            cmd.add_argument("--mode", default="turn", choices=["turn", "prompt"])
            cmd.add_argument("--tz", help="IANA zone (default: SCHEDULER_TIMEZONE)")
            cmd.add_argument(
                "--notify", default="failures", choices=["failures", "always", "never"]
            )
            cmd.add_argument("--on-missed", default="run", choices=["run", "skip"])
        elif name != "status":
            cmd.add_argument("task", help="task name or id")
        if name == "runs":
            cmd.add_argument("--limit", type=int, default=20)
        if name == "rm":
            cmd.add_argument("--yes", action="store_true", help="don't ask")
        cmd.set_defaults(func=handler)


    runtime = sub.add_parser("runtime", help="an agent's runtime: signing it in")
    runtime_sub = runtime.add_subparsers(dest="runtime_command", required=True)
    r_login = runtime_sub.add_parser(
        "login",
        help="sign a claude, codex or antigravity agent in, in its own home (claude: a Claude subscription or "
        "Console account; codex: a ChatGPT account; antigravity: a Google account). A key goes in LLM_API_KEY or AGENTS_LLM_API_KEY__<AGENT> instead",
    )
    r_login.add_argument("agent")
    r_login.set_defaults(func=_cmd_runtime_login)

    sessions = sub.add_parser("sessions", help="conversation memory")
    sessions_sub = sessions.add_subparsers(dest="sessions_command", required=True)
    s_list = sessions_sub.add_parser("list", help="every conversation the engine remembers")
    s_list.add_argument("--agent", default=None)
    s_list.set_defaults(func=_cmd_sessions, run=_sessions_list)
    s_del = sessions_sub.add_parser(
        "delete", help="forget one conversation (inventory row + the runtime's memory)"
    )
    s_del.add_argument("agent")
    s_del.add_argument("conversation_id")
    s_del.set_defaults(func=_cmd_sessions, run=_sessions_delete)
    s_purge = sessions_sub.add_parser("purge-idle", help="forget conversations idle for N+ days")
    s_purge.add_argument("--days", type=int, required=True)
    s_purge.add_argument("--agent", default=None)
    s_purge.set_defaults(func=_cmd_sessions, run=_sessions_purge_idle)

    store_cmd = sub.add_parser("store", help="the inventory's database")
    store_sub = store_cmd.add_subparsers(dest="store_command", required=True)
    s_migrate = store_sub.add_parser(
        "migrate", help="move the schema to a revision — the newest by default (sqlite, sql)"
    )
    s_migrate.add_argument(
        "--to", default=None, metavar="REVISION",
        help="the revision to move to, forward or back; 'base' drops every table of the inventory",
    )
    s_migrate.add_argument("--yes", action="store_true", help="move back without asking")
    s_migrate.set_defaults(func=_cmd_store_migrate)

    mm = sub.add_parser("mm", help="Mattermost helpers")
    mm_sub = mm.add_subparsers(dest="mm_command", required=True)
    boot = mm_sub.add_parser(
        "bootstrap-token",
        help="log in with admin credentials and print a fresh PAT to stdout",
    )
    boot.add_argument("--url", required=True)
    boot.add_argument("--login-id", required=True)
    boot.add_argument(
        "--password-stdin", action="store_true", help="read the password from stdin"
    )
    boot.set_defaults(func=_cmd_mm_bootstrap_token)

    provision = sub.add_parser("provision", help="provision engine-owned bots")
    prov_sub = provision.add_subparsers(dest="target", required=True)
    support = prov_sub.add_parser("support", help="bot for the bundled support agent")
    support.add_argument("--username", default="support")
    support.add_argument("--mm-url")
    support.add_argument("--admin-token")
    support.add_argument("--team")
    support.add_argument("--env-file")
    support.add_argument("--yes", action="store_true")
    support.set_defaults(func=_cmd_provision)

    ws = sub.add_parser("ws", help="ws gateway helpers")
    ws_sub = ws.add_subparsers(dest="ws_command", required=True)
    add_service = ws_sub.add_parser(
        "add-service",
        help="register a client service on the ws hub (generates its token)",
    )
    add_service.add_argument("name", help="service slug (lowercase, digits, hyphens)")
    add_service.add_argument(
        "--agents", help="CSV allowlist of agents it may address (default: all ws agents)"
    )
    add_service.add_argument("--env-file")
    add_service.set_defaults(func=_cmd_ws_add_service)

    http = sub.add_parser("http", help="http gateway helpers")
    http_sub = http.add_subparsers(dest="http_command", required=True)
    add_caller = http_sub.add_parser(
        "add-caller",
        help="register a program on the http hub (generates its token)",
    )
    add_caller.add_argument("name", help="caller slug (lowercase, digits, hyphens)")
    add_caller.add_argument(
        "--agents", help="CSV allowlist of agents it may address (default: all http agents)"
    )
    add_caller.add_argument("--env-file")
    add_caller.set_defaults(func=_cmd_http_add_caller)

    connections = sub.add_parser("connections", help="people's connected accounts")
    connections_sub = connections.add_subparsers(dest="connections_command", required=True)
    key = connections_sub.add_parser(
        "key", help="add a new sealing key first in CONNECTIONS_KEYS (the old ones keep opening)",
    )
    key.add_argument("--env-file")
    key.set_defaults(func=_cmd_connections_key)

    health = sub.add_parser("health", help="check Mattermost + agents dir")
    health.set_defaults(func=_cmd_health)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return args.func(args)
    except TaskError as exc:
        # An expected refusal — no such task, a schedule that doesn't parse — is
        # a message, not a stack trace.
        print(f"✘ {exc}", file=sys.stderr)
        return 1
    except ValidationError as exc:
        # A setting the engine would refuse to start on: said the way the
        # engine's own check words it, once per bad value.
        for error in exc.errors():
            print(f"✘ settings: {error['msg'].removeprefix('Value error, ')}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\naborted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Opening a conversation's session: the handshake, then the session itself —
new, or the one remembered resumed — the way the runtime takes one
(``Adapter.traits``). What of it the engine cannot do without is refused here,
before any turn (``AcpUnavailable``).
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Any

from acp import PROTOCOL_VERSION, RequestError
from acp.client.connection import ClientSideConnection
from acp.schema import (
    ClientCapabilities,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    HttpMcpServer,
    Implementation,
    SystemPrompt,
    TextContentBlock,
)

from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.spec import SYSTEM_PROMPT_FILE
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.errors import (
    AUTH_REQUIRED_CODE,
    AcpUnavailable,
    not_logged_in,
)
from crucible.runtimes.acp.profiles import AcpProfile
from crucible.runtimes.acp.session_control import SessionControl

logger = logging.getLogger(__name__)

# What the engine calls itself to the adapter, and its version when the
# composition gave none.
CLIENT_NAME = "crucible"
UNVERSIONED = "0"
# How long an adapter that tells its own agent from the engine's by the commands
# a session lists is given to list them, and what is said when it runs its own.
COMMANDS_LISTED_S = 20.0
OWN_AGENT_REFUSED = (
    "agent {agent}: the runtime did not take the agent it was given ({why}); it would have run its own, "
    "with every tool it has"
)


class Resuming(Enum):
    """How the runtime takes a remembered session up again."""

    COPY = auto()  # in a copy of it (``session/fork``)
    RESUME = auto()
    LOAD = auto()  # its history replayed as updates
    NONE = auto()  # the runtime offers no way the engine takes


@dataclass(frozen=True)
class Offered:
    """What the runtime said in the handshake it can do, of what the engine asks."""

    resuming: Resuming
    can_delete: bool
    steering: bool


def system_prompt_text(profile: AcpProfile) -> str:
    """The agent's personality (its ``SYSTEM.md``), then how its prompts are
    framed, then the profile's own addition (a gateway's formatting rules)."""
    path = profile.config_dir / SYSTEM_PROMPT_FILE
    try:
        personality = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AcpUnavailable(f"agent {profile.name}: {path} could not be read: {exc}") from exc
    parts = (personality.strip(), ENVELOPE_NOTE if profile.envelope_note else "", profile.append_system_prompt)
    return "\n\n".join(part for part in parts if part)


async def shake_hands(
    conn: ClientSideConnection, *, profile: AcpProfile, adapter: Adapter, version: str,
    takes_forms: bool, serves_tools: bool, death_detail: Callable[[str], Awaitable[str]],
) -> Offered:
    """Initialize the connection: ``takes_forms`` says there is a person to
    fill one, ``serves_tools`` that the engine's tools must reach the model.
    ``death_detail`` adds what is known of a process that did not answer."""
    try:
        init = await conn.initialize(
            protocol_version=PROTOCOL_VERSION,
            client_capabilities=ClientCapabilities(
                terminal=False,
                elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities()) if takes_forms else None,
            ),
            client_info=Implementation(name=CLIENT_NAME, version=version or UNVERSIONED),
        )
    except (RequestError, ConnectionError, OSError) as exc:
        raise AcpUnavailable(
            f"agent {profile.name}: the adapter did not answer the handshake ({await death_detail(str(exc))})"
        ) from exc
    response = init.model_dump(exclude_none=True, by_alias=True)
    caps: dict[str, Any] = response.get("agentCapabilities") or {}
    session_caps: dict[str, Any] = caps.get("sessionCapabilities") or {}
    if serves_tools and not (caps.get("mcpCapabilities") or {}).get("http"):
        raise AcpUnavailable(
            f"agent {profile.name}: this adapter takes no MCP server over HTTP, so the engine's tools could not reach it"
        )
    if adapter.traits.takes_system_prompt and session_caps.get("systemPrompt") is None:
        raise AcpUnavailable(
            f"agent {profile.name}: this adapter takes no system prompt, so its SYSTEM.md could not be handed to it"
        )
    if adapter.traits.resumes_by_fork:
        resuming = Resuming.COPY if session_caps.get("fork") is not None else Resuming.NONE
    elif session_caps.get("resume") is not None:
        resuming = Resuming.RESUME
    else:
        resuming = Resuming.LOAD if caps.get("loadSession") else Resuming.NONE
    return Offered(
        resuming=resuming, can_delete=session_caps.get("delete") is not None,
        steering=any(_takes_steering(meta) for meta in (response.get("_meta"), caps.get("_meta"))),
    )


def _takes_steering(meta: Any) -> bool:
    steering = meta.get("steering") if isinstance(meta, dict) else None
    return isinstance(steering, dict) and steering.get("supported") is True


def session_request(
    *, profile: AcpProfile, adapter: Adapter, options: Sequence[Any], builtins: Sequence[str],
    cwd: Path, kit: Path | None, engine_server: HttpMcpServer | None,
) -> dict[str, Any]:
    """What a session is opened with, whichever way it is, as the SDK's
    request methods take it.

    They take the request's _meta as their extra keywords: spread, its keys
    are _meta's own; passed as field_meta=, the whole of it lands under a key
    of that name, and the adapter, finding no options it knows, runs with
    every default."""
    prompt = SystemPrompt(
        mode=profile.system_prompt_mode, content=[TextContentBlock(text=system_prompt_text(profile))],
    ) if adapter.traits.takes_system_prompt else None
    return {
        "cwd": str(cwd), "mcp_servers": [engine_server] if engine_server is not None else [],
        "additional_directories": adapter.additional_directories(kit) or None,
        "system_prompt": prompt, "config_options": list(options) if adapter.traits.takes_options else None,
        **adapter.session_meta(builtins, kit),
    }


async def open_session(
    conn: ClientSideConnection, request: dict[str, Any], *, agent: str, remembered: str, resuming: Resuming,
    opened: Callable[[str, Any], None],
) -> str:
    """Resume the session ``remembered`` ("" for none), or open a new one when
    there is none or it cannot be resumed. ``opened`` is told its id
    and the answer the moment that comes, before anything else is read: what
    the runtime says of the session next is told by the id. The id of the
    session this one is a copy of, or ""."""
    if remembered:
        try:
            if resuming is Resuming.COPY:
                copy = await conn.fork_session(session_id=remembered, **request)
                opened(copy.session_id, copy)
            elif resuming is Resuming.RESUME:
                opened(remembered, await conn.resume_session(session_id=remembered, **request))
            elif resuming is Resuming.LOAD:
                # The history comes back as updates; no turn is in flight,
                # so they are read as what they are — a replay.
                opened(remembered, await conn.load_session(session_id=remembered, **request))
            else:
                raise RequestError.method_not_found("session/resume")
            return remembered if resuming is Resuming.COPY else ""
        except RequestError as exc:
            if exc.code == AUTH_REQUIRED_CODE:
                raise not_logged_in(agent, exc) from exc
            logger.warning(
                "agent %s: session %s could not be resumed (%s); the conversation starts afresh", agent, remembered, exc,
            )
    try:
        made = await conn.new_session(**request)
    except RequestError as exc:
        if exc.code == AUTH_REQUIRED_CODE:
            # Asked as the session opens by an adapter that checks the login
            # then, rather than at the prompt.
            raise not_logged_in(agent, exc) from exc
        raise AcpUnavailable(f"agent {agent}: the adapter refused a session: {exc}") from exc
    opened(made.session_id, made)
    return ""


async def check_agent_taken(control: SessionControl, *, agent: str, adapter: Adapter) -> None:
    """Refuse a session that runs the runtime's own agent instead of the one it
    was started with, where the commands it lists tell the two apart
    (``SessionTraits.commands_tell_agent``) — and one that lists none in time,
    since nothing then says which it is."""
    if not adapter.traits.commands_tell_agent:
        return
    listed = await control.commands_listed(COMMANDS_LISTED_S)
    if not listed:
        raise AcpUnavailable(OWN_AGENT_REFUSED.format(agent=agent, why="it listed no commands to tell by"))
    if adapter.runs_own_agent(listed):
        raise AcpUnavailable(OWN_AGENT_REFUSED.format(agent=agent, why="its session lists the runtime's own commands"))


async def set_options(conn: ClientSideConnection, acp_session_id: str, options: Sequence[Any], *, agent: str) -> None:
    """The session's options, one request each, for a runtime that takes none
    as a session opens. One it refuses is the profile's to change."""
    for option in options:
        try:
            await conn.set_config_option(config_id=option.config_id, session_id=acp_session_id, value=option.value)
        except RequestError as exc:
            raise AcpUnavailable(f"agent {agent}: the runtime refused {option.config_id} {option.value!r}: {exc}") from exc

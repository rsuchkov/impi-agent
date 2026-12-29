# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Errors for the ACP runtime driver.

These subclass the runtime-agnostic ``crucible.ports.agent`` errors so flows can
catch ``AgentError``/``AgentTimeout`` without knowing the runtime speaks ACP."""

import logging

from acp import RequestError

from crucible.ports.agent.errors import (
    AgentError,
    AgentStalled,
    AgentTimeout,
    AgentUnavailable,
)

logger = logging.getLogger(__name__)

# The adapter's code for a session or a prompt it cannot run for want of a
# login, and what the engine says of it.
AUTH_REQUIRED_CODE = -32000
NOT_LOGGED_IN = "agent {agent} is not logged in on its runtime: log its account in, or hand it a key"


class AcpError(AgentError):
    """Base class for all ACP-driver failures."""


class AcpProtocolError(AcpError):
    """The adapter answered something the protocol does not allow for."""


class AcpProcessError(AcpError):
    """The adapter process died, exited non-zero, or its pipe broke."""


class AcpTimeout(AcpError, AgentTimeout):
    """A prompt did not produce a final result within the allotted time."""


class AcpStalled(AcpTimeout, AgentStalled):
    """The adapter reported nothing for the turn's idle limit while no tool ran
    and nobody was waited on: a hang, not long work."""


class AcpSlashCommandRefused(AcpError):
    """A prompt the program would take as a command of its own rather than a
    message to the model — one starting with ``/``: the adapter runs some
    itself (fetching and installing plugins), Claude Code the rest. Refused
    before it is sent unless the call hands it as a person's command
    (``as_command``) on a profile that hands the adapter's commands to a
    client (``AcpProfile.session_control``); a person's message comes with
    its speaker line unless the flow passes it on as a command, so only a
    prompt the engine passes on as written — a task's — can be one."""


class AcpUnavailable(AcpError, AgentUnavailable):
    """The adapter could not be started, or refused the session before any
    turn: the program is missing, it cannot take the engine's tools or a
    system prompt, or the agent's account is not logged in. Nothing ran, and
    the fix is a deployment one."""


def not_logged_in(agent: str, exc: RequestError) -> AcpUnavailable:
    """The failure for a request refused for want of a login. The adapter's own
    words say which: a sign-out, or an account it will not bill
    (``data.reason``); the log keeps them."""
    reason = exc.data.get("reason") if isinstance(exc.data, dict) else None
    logger.warning(
        "agent %s: the adapter requires authentication: %s%s", agent, exc, f" (reason: {reason})" if reason else "",
    )
    return AcpUnavailable(NOT_LOGGED_IN.format(agent=agent))

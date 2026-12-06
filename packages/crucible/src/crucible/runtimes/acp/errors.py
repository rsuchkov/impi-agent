"""Errors for the ACP runtime driver.

These subclass the runtime-agnostic ``crucible.ports.agent`` errors so flows can
catch ``AgentError``/``AgentTimeout`` without knowing the runtime speaks ACP."""

from crucible.ports.agent.errors import (
    AgentError,
    AgentStalled,
    AgentTimeout,
    AgentUnavailable,
)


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


class AcpUnavailable(AcpError, AgentUnavailable):
    """The adapter could not be started, or refused the session before any
    turn: the program is missing, it cannot take the engine's tools or a
    system prompt, or the agent's account is not logged in. Nothing ran, and
    the fix is a deployment one."""

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SessionControl: the modes of one conversation's session and the program's own
commands — what the runtime says of them, what a client asks of them.

With the profile's ``session_control`` on, both are handed to the turns
(``SessionModes``, ``CommandsAvailable``), and a mode a client chooses is set,
noted for the conversation and put back in a later process; off, nobody is told
and no mode is taken. Either way what the runtime says is kept: the commands a
session lists may also tell whose agent it runs (``Adapter.runs_own_agent``).
A mode in which the runtime asks the engine nothing (``Adapter.asking_modes``)
is said in the log as a warning, however the session came to it.
"""

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from typing import Any

from acp import RequestError
from acp.client.connection import ClientSideConnection

from crucible.ports.agent.session_control import (
    MODE_REFUSED_BY_RUNTIME,
    MODE_REFUSED_OFF,
    MODE_REFUSED_UNKNOWN,
    RUNTIME_COMMANDS,
    SESSION_MODES,
    CommandsAvailable,
    ModeRefused,
    SessionModes,
)
from crucible.ports.agent.session_notes import SessionNotes
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.events import (
    UPDATE_COMMANDS,
    PromptTurn,
    commands_of,
    modes_of,
)
from crucible.runtimes.acp.profiles import AcpProfile

logger = logging.getLogger(__name__)

# What the log says of a session put in a mode in which the runtime asks the
# engine nothing, by how it got there.
UNASKED_MODE_WARNING = (
    "agent %s: conversation %s is in mode %r (%s), in which the runtime does not ask the engine before it acts: "
    "runtime.confirm and the refusals of writes into its home or naming no file no longer stand before its "
    "built-ins' calls, nor the allowlist before a built-in the runtime cannot leave out — only its confinement does"
)
MODE_SET_BY_CLIENT = "chosen by a client"
MODE_PUT_BACK = "restored in a new process"
MODE_SET_BY_RUNTIME = "the runtime's own change"


class SessionControl:
    """The modes and commands of a session, as last said, and which of the two
    the turns have not been told since — told at the next turn's start when
    they changed between turns."""

    def __init__(self, *, profile: AcpProfile, adapter: Adapter, session_id: str, notes: SessionNotes | None) -> None:
        self._profile = profile
        self._adapter = adapter
        self._session_id = session_id
        self._notes = notes
        # None until the runtime says.
        self._modes: SessionModes | None = None
        self._commands: CommandsAvailable | None = None
        self._untold: set[str] = set()
        # The commands listed for a session before its opening was answered,
        # by its id, and whether this session's have been listed.
        self._listed_early: dict[str, Any] = {}
        self._listed = asyncio.Event()

    # -- what the runtime says --------------------------------------------------

    def opened(self, acp_session_id: str, response: Any) -> None:
        """The conversation's session was opened: the modes the answer says it
        has, and the commands already listed for it, for the first turn."""
        dumped = response.model_dump(exclude_none=True, by_alias=True) if response is not None else {}
        self._modes = modes_of(dumped.get("modes"))
        if self._modes is not None:
            self._untold.add(SESSION_MODES)
        if acp_session_id in self._listed_early:
            self._take_commands(self._listed_early[acp_session_id])
        self._listed_early.clear()

    def said_early(self, acp_session_id: str, kind: str, update: Mapping[str, Any]) -> None:
        """An update that came before the answer that opens its session."""
        if kind == UPDATE_COMMANDS:
            self._listed_early[acp_session_id] = update.get("availableCommands")

    async def said(self, kind: str, update: Mapping[str, Any], turn: PromptTurn | None) -> None:
        """The runtime changed the session's mode, or listed its commands."""
        if kind == UPDATE_COMMANDS:
            self._take_commands(update.get("availableCommands"))
            await self._pass_on(RUNTIME_COMMANDS, turn)
            return
        mode = str(update.get("currentModeId") or "")
        if not mode or (self._modes is not None and self._modes.current == mode):
            return
        self._modes = dataclasses.replace(self._modes, current=mode) if self._modes is not None else SessionModes(current=mode)
        self._warn_if_unasked(mode, MODE_SET_BY_RUNTIME)
        await self._pass_on(SESSION_MODES, turn)

    async def commands_listed(self, timeout: float) -> frozenset[str]:
        """The names of the commands the session lists, waited for; empty when
        it lists none in time."""
        try:
            await asyncio.wait_for(self._listed.wait(), timeout)
        except asyncio.TimeoutError:
            return frozenset()
        return frozenset(command.name for command in self._commands.commands) if self._commands is not None else frozenset()

    # -- what the turns are told ------------------------------------------------

    async def catch_up(self, turn: PromptTurn) -> None:
        """Tell a turn that begins what changed since the last one."""
        for kind in sorted(self._untold):
            await self._pass_on(kind, turn)

    # -- what a client asks -----------------------------------------------------

    def require_on(self) -> None:
        """Raise ``ModeRefused`` where the profile leaves the session's mode to
        no client."""
        if not self._profile.session_control:
            raise ModeRefused(
                MODE_REFUSED_OFF,
                f"agent {self._profile.name}: runtime.session_control is off; its session's mode is not a client's to set",
            )

    async def set_mode(self, conn: ClientSideConnection, acp_session_id: str, mode: str) -> SessionModes:
        """Put the session in ``mode``, one the runtime offers, and note it
        for the conversation. Raises ``ModeRefused``. The modes as they stand
        after are the answer; the turns are not told again of a change their
        caller already has."""
        self.require_on()
        name = self._profile.name
        if self._modes is None or not self._modes.offers(mode):
            offered = ", ".join(m.id for m in self._modes.available) if self._modes is not None else ""
            raise ModeRefused(
                MODE_REFUSED_UNKNOWN, f"agent {name}: the runtime offers no mode {mode!r} here (it offers: {offered or 'none'})",
            )
        # Taken as set before the answer: the runtime may say the change
        # before it answers, and that is no change of its own.
        before, self._modes = self._modes, dataclasses.replace(self._modes, current=mode)
        try:
            await conn.set_session_mode(session_id=acp_session_id, mode_id=mode)
        except (RequestError, ConnectionError) as exc:
            self._modes = before
            raise ModeRefused(MODE_REFUSED_BY_RUNTIME, f"agent {name}: the runtime did not set mode {mode!r}: {exc}") from exc
        self._untold.discard(SESSION_MODES)
        await self._note_mode(mode)
        logger.info("agent %s: conversation %s put in mode %r by a client", name, self._session_id, mode)
        self._warn_if_unasked(mode, MODE_SET_BY_CLIENT)
        return self._modes

    async def restore_mode(self, conn: ClientSideConnection, acp_session_id: str, chosen: str) -> None:
        """Put a session opened anew back in the mode a client chose for the
        conversation (``chosen``, as noted; "" for none) — with the setting
        on, and while the runtime offers it."""
        if not chosen or not self._profile.session_control or self._modes is None:
            return
        if not self._modes.offers(chosen):
            logger.warning(
                "agent %s: conversation %s was in mode %r, which the runtime no longer offers; it stays in %r",
                self._profile.name, self._session_id, chosen, self._modes.current,
            )
            return
        if self._modes.current != chosen:
            before, self._modes = self._modes, dataclasses.replace(self._modes, current=chosen)
            try:
                await conn.set_session_mode(session_id=acp_session_id, mode_id=chosen)
            except RequestError as exc:
                self._modes = before
                logger.warning(
                    "agent %s: conversation %s could not be put back in mode %r (%s); it stays in %r",
                    self._profile.name, self._session_id, chosen, exc, before.current,
                )
                return
        logger.info("agent %s: conversation %s put back in mode %r", self._profile.name, self._session_id, chosen)
        self._warn_if_unasked(chosen, MODE_PUT_BACK)

    # -- internals --------------------------------------------------------------

    def _take_commands(self, listed: Any) -> None:
        self._commands = commands_of(listed)
        if self._commands.commands:
            self._listed.set()
        self._untold.add(RUNTIME_COMMANDS)

    async def _pass_on(self, kind: str, turn: PromptTurn | None) -> None:
        """Tell the turn in flight what the modes or the commands are now —
        with the setting on; nobody is told otherwise. Between turns, the next
        turn is told."""
        if not self._profile.session_control:
            return
        if turn is None:
            self._untold.add(kind)
            return
        self._untold.discard(kind)
        event = self._modes if kind == SESSION_MODES else self._commands
        if event is not None:
            await turn.notify(event)

    def _warn_if_unasked(self, mode: str, how: str) -> None:
        if mode not in self._adapter.asking_modes:
            logger.warning(UNASKED_MODE_WARNING, self._profile.name, self._session_id or "-", mode, how)

    async def _note_mode(self, mode: str) -> None:
        """Note the mode a client chose, for a later process of the
        conversation. The session is in it already: a note that could not be
        written is said, and the next process starts in the asking mode."""
        if self._notes is None:
            return
        try:
            await self._notes.note_session_mode(self._profile.name, self._session_id, mode)
        except Exception as exc:  # noqa: BLE001 - the mode is set; only a later process misses it
            logger.warning(
                "agent %s: mode %r of conversation %s was not noted (%s); a later process starts without it",
                self._profile.name, mode, self._session_id, exc,
            )

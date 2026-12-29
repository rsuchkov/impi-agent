# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AcpSession: one conversation's ACP connection to an adapter process.

One session = one conversation = one adapter process with one ACP session open
in it. The engine is the ACP *client*: it opens the session (``opening``: new,
or resumed from the id noted for the conversation — ``SessionNotes``,
where the process cannot write), sends each turn as a prompt, answers what the
runtime asks on the way (``requests``), follows the session's modes and the
runtime's commands (``session_control``), and reads the turn's result off the
prompt's response (``events``). Only one turn runs at a time; the pool
serialises the rest. What is here is the turn, and the session's life around it.

A prompt that reads as a command goes to the adapter only when the call hands
it as a person's (``as_command``) and the profile's ``session_control`` is on;
from any other call it is refused.

The engine's tools reach the model through the tool server, as an MCP server
the session is told about (``engine_server``): the HTTP door pi's bridge posts
to, past the same token, session and proof. The adapter hands that server on
to the runtime over its own stdio, so none of it is in the process's
environment.
"""

import asyncio
import base64
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, cast

from acp import Client, RequestError
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AcceptElicitationResponse,
    DeclineElicitationResponse,
    HttpMcpServer,
    ImageContentBlock,
    RequestPermissionResponse,
    TextContentBlock,
)

from crucible.confinement import ProcessScope
from crucible.ports.agent.confirmation import BuiltinConfirmation
from crucible.ports.agent.events import ToolFinished
from crucible.ports.agent.runtime import NO_DELTAS, Deltas, EventCallback, PromptImage
from crucible.ports.agent.session_control import (
    MODE_REFUSED_NO_SESSION,
    ModeRefused,
    SessionModes,
    reads_as_command,
)
from crucible.ports.agent.session_notes import SessionNotes
from crucible.ports.agent.ui import UiBridge
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.errors import (
    AUTH_REQUIRED_CODE,
    AcpError,
    AcpProcessError,
    AcpSlashCommandRefused,
    AcpStalled,
    AcpTimeout,
    not_logged_in,
)
from crucible.runtimes.acp.events import (
    UPDATE_COMMANDS,
    UPDATE_CURRENT_MODE,
    AcpResult,
    PromptTurn,
)
from crucible.runtimes.acp.opening import (
    check_agent_taken,
    open_session,
    session_request,
    set_options,
    shake_hands,
)
from crucible.runtimes.acp.profiles import AcpProfile
from crucible.runtimes.acp.requests import AdapterRequests
from crucible.runtimes.acp.session_control import SessionControl
from crucible.runtimes.common.limits import (
    ActiveClock,
    TurnLimits,
    TurnStalled,
    limit_turn,
)
from crucible.runtimes.common.process import RuntimeProcess

logger = logging.getLogger(__name__)

# A person writing into the running turn: an extension method an adapter
# answers when its ``_meta.steering.supported`` says so (standardisation pending).
STEERING_METHOD = "session/steering"
STEERING_INJECTED = "injected"
# How long a cancelled prompt is given to come back before the session is
# given up on as unusable.
CANCEL_SETTLE_S = 5.0


class AcpSession:
    """Owns an adapter process and one ACP session in it (``RuntimeSession``)."""

    def __init__(
        self,
        process: RuntimeProcess,
        *,
        profile: AcpProfile,
        adapter: Adapter,
        session_id: str,
        notes: SessionNotes | None = None,
        home: Path | None = None,
        cwd: Path,
        kit: Path | None = None,
        delete_session: Callable[[str], Awaitable[None]] | None = None,
        process_scope: ProcessScope | None = None,
        version: str = "",
        engine_server: HttpMcpServer | None = None,
        proof_session_id: str = "",
        ui_bridge: UiBridge | None = None,
        confirmation: BuiltinConfirmation | None = None,
    ) -> None:
        self._process = process
        self._profile = profile
        self._adapter = adapter
        # What the adapter laid out for the agent, in the engine's directory —
        # its skills, or the agent itself; None when nothing was.
        self._kit = kit
        # The engine's id for the conversation ("" for a memoryless run): what
        # the tool service is told the call is for.
        self._session_id = session_id
        # Where the ACP session's id and the mode a client chose are noted for
        # the conversation, and read back by a later process: never where the
        # process can write — both decide what that process goes on from and
        # may do unasked. None for a memoryless run: nothing is noted.
        self._notes = notes
        # The directory the session is opened in.
        self._cwd = cwd
        # Deletes a session by the program's own command, for a runtime with no
        # ``session/delete`` (``Adapter.delete_command``).
        self._delete_session = delete_session
        # The session this one was copied from, until the copy is noted: the
        # note names it still, so it is what a later process would resume.
        self._copied_from = ""
        self.process_scope = process_scope
        self._version = version
        # The engine's tools, as the MCP server the session is told about;
        # None = the agent has no typed tools.
        self._engine_server = engine_server
        # The session the process proves at the tool server, revoked with the
        # process (the pool's to do): the conversation's id, or a memoryless
        # run's own.
        self.proof_session_id = proof_session_id
        # Whether there is a person to fill a form the model puts.
        self._takes_forms = ui_bridge is not None
        self._conn: ClientSideConnection | None = None
        self._acp_session_id = ""
        self._can_delete = False
        self._steering = False
        self._turn: PromptTurn | None = None
        self._clock = ActiveClock()
        self._requests = AdapterRequests(
            profile=profile, adapter=adapter, session_id=session_id, home=home, kit=kit, cwd=cwd, clock=self._clock,
            ui_bridge=ui_bridge, confirmation=confirmation,
        )
        self._control = SessionControl(profile=profile, adapter=adapter, session_id=session_id, notes=notes)
        self._closed = False
        # A turn stopped by the engine and not seen to end: the adapter may
        # still be running it, so no other turn goes to this session.
        self._poisoned = False
        # The connection ended under us: the process is gone.
        self._dead = False
        # The engine asked for the turn in flight to stop: one the runtime ends
        # as cancelled after that did not end over a refusal.
        self._cancel_requested = False

    # -- RuntimeSession ---------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._turn is not None

    @property
    def usable(self) -> bool:
        return not (self._closed or self._poisoned or self._dead) and self._process.alive

    def start(self) -> None:
        """The connection listens from the moment it is opened; nothing to do."""

    def pause_clock(self) -> AbstractAsyncContextManager[None]:
        return self._clock.pause()

    async def steer(self, text: str) -> bool:
        """Put ``text`` to the turn in flight, for the model to read before its
        next call — when the adapter takes steering. False otherwise: the
        caller then makes a turn of it."""
        turn = self._turn
        if turn is None or turn.future.done() or not self._steering or self._conn is None:
            return False
        if reads_as_command(text):
            logger.warning("agent %s: a message reading as a command is not put to the turn", self._profile.name)
            return False
        turn.steer_sent(text)
        try:
            answer = await self._conn.ext_method(
                STEERING_METHOD, {"sessionId": self._acp_session_id, "prompt": [{"type": "text", "text": text}]},
            )
        except RequestError as exc:
            logger.info("agent %s: steering refused (%s)", self._profile.name, exc)
            answer = {}
        if answer.get("outcome") != STEERING_INJECTED:
            turn.steer_refused(text)
            return False
        return True

    async def cancel(self, *, timeout: float) -> bool:
        """Interrupt the turn in flight without ending the session: the adapter
        ends the prompt on its own (``stopReason: cancelled``), the caller gets
        that as the turn's result. False if it did not end in time — the owner
        then has to drop the session."""
        turn = self._turn
        if turn is None or turn.future.done():
            return False
        await self._request_cancel()
        return await self._settled(turn, timeout)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._requests.close()
        turn = self._turn
        if turn is not None and not turn.future.done():
            turn.future.set_exception(AcpProcessError("Session closed during an in-flight turn"))
        try:
            if self._conn is not None:
                await self._conn.close()
        finally:
            await self._process.end()

    # -- the session's life -----------------------------------------------------

    async def open(self) -> None:
        """Handshake, then the conversation's session: resumed from the id the
        engine remembered, or new. Raises ``AcpUnavailable`` when the adapter
        cannot do what the engine needs of it."""
        # Some of what the engine needs — the adapter's questions about a
        # login among it — comes over routes the SDK still gates as unstable.
        conn = ClientSideConnection(
            cast(Client, _EngineSide(self)), self._process.writer, self._process.reader, use_unstable_protocol=True,
        )
        self._conn = conn
        agent, adapter = self._profile.name, self._adapter
        offered = await shake_hands(
            conn, profile=self._profile, adapter=adapter, version=self._version, takes_forms=self._takes_forms,
            serves_tools=self._engine_server is not None, death_detail=self._death_detail,
        )
        self._can_delete, self._steering = offered.can_delete, offered.steering
        options = adapter.session_options(model=self._profile.model, thinking=self._profile.thinking)
        request = session_request(
            profile=self._profile, adapter=adapter, options=options, builtins=sorted(self._requests.allowed),
            cwd=self._cwd, kit=self._kit, engine_server=self._engine_server,
        )
        note = await self._notes.session_note(agent, self._session_id) if self._notes is not None else None
        remembered = note.resume_id if note is not None else ""
        self._copied_from = await open_session(
            conn, request, agent=agent, remembered=remembered, resuming=offered.resuming, opened=self._opened,
        )
        try:
            await check_agent_taken(self._control, agent=agent, adapter=adapter)
            if not adapter.traits.takes_options:
                await set_options(conn, self._acp_session_id, options, agent=agent)
        except BaseException:  # refused, cancelled, the process gone
            if self._copied_from:
                await self._delete_by_command(self._acp_session_id)  # a copy no note will ever name
            raise
        if self._acp_session_id != remembered:
            await self._note_session()
        await self._control.restore_mode(conn, self._acp_session_id, note.session_mode if note is not None else "")

    def _opened(self, acp_session_id: str, response: Any) -> None:
        self._acp_session_id = acp_session_id
        self._control.opened(acp_session_id, response)

    async def prompt(
        self, message: str, *, limits: TurnLimits, images: Sequence[PromptImage] = (),
        on_event: EventCallback | None = None, deltas: Deltas = NO_DELTAS, as_command: bool = False,
    ) -> AcpResult:
        """Run a turn on ``message``. One reading as a command
        (``reads_as_command``) goes to the program as written only when the
        call hands it as a person's command (``as_command``) and the profile
        passes commands (``session_control``); otherwise it is refused
        (``AcpSlashCommandRefused``) — never sent to the model either, where
        the program would run it all the same."""
        if self._closed:
            raise AcpProcessError("Session is closed")
        if self._poisoned:
            raise AcpProcessError("Session is poisoned after a timeout; discard it and spawn a fresh one")
        if self._turn is not None:
            raise RuntimeError("A turn is already in flight on this session")
        if reads_as_command(message) and not (as_command and self._profile.session_control):
            why = "runtime.session_control is off" if not self._profile.session_control else "not handed as a person's command"
            raise AcpSlashCommandRefused(
                f"agent {self._profile.name}: a prompt starting with '/' would be the program's own command, "
                f"not a message to the model; refused ({why})"
            )
        turn = PromptTurn(self._adapter, on_event, deltas=deltas)
        self._turn = turn
        self._requests.begin_turn()
        self._cancel_requested = False
        # This turn's accounting starts now. A wait already open (a gate
        # holding from just before the turn began) keeps holding.
        self._clock.begin_turn()
        blocks: list[TextContentBlock | ImageContentBlock] = [TextContentBlock(text=message)]
        blocks += [
            ImageContentBlock(data=base64.b64encode(image.data).decode("ascii"), mime_type=image.mime) for image in images
        ]
        sending: asyncio.Future[None] | None = None
        try:
            # What changed between turns — the modes the session opened in, the
            # commands the runtime listed meanwhile — goes out first.
            await self._control.catch_up(turn)
            sending = asyncio.ensure_future(self._send(turn, blocks))
            result = await limit_turn(turn.future, turn, limits, clock=self._clock, say=self._say)
            await turn.notify(turn.model_call_ended(result))
            await self._note_session()
            return result
        except asyncio.TimeoutError:
            logger.warning("agent %s: the turn did not finish within %.1fs; cancelling", self._profile.name, limits.timeout)
            await self._stop(turn)
            raise AcpTimeout(f"the adapter did not finish within {limits.timeout:.0f}s") from None
        except TurnStalled:
            logger.warning("agent %s: nothing reported for %.1fs; cancelling the stalled turn", self._profile.name, limits.idle_timeout)
            await self._stop(turn)
            raise AcpStalled(f"the adapter reported nothing for {limits.idle_timeout:.0f}s") from None
        finally:
            self._turn = None
            if sending is not None and not sending.done():
                sending.cancel()

    async def forget(self) -> None:
        """Delete the conversation on the adapter's side, where its transcript
        is; the engine's note of it is the runtime's to forget (``reset``)."""
        if self._acp_session_id and self._can_delete and self._conn is not None:
            try:
                await self._conn.delete_session(session_id=self._acp_session_id)
            except RequestError as exc:
                logger.warning("agent %s: session %s was not deleted: %s", self._profile.name, self._acp_session_id, exc)

    async def set_mode(self, mode: str) -> SessionModes:
        """Put the session in ``mode``, for a client (``RuntimeControl``).
        Raises ``ModeRefused``."""
        self._control.require_on()
        if self._conn is None or not self.usable or not self._acp_session_id:
            raise ModeRefused(MODE_REFUSED_NO_SESSION, f"agent {self._profile.name}: no live session of this conversation")
        return await self._control.set_mode(self._conn, self._acp_session_id, mode)

    # -- what the adapter sends -------------------------------------------------

    async def permission(self, session_id: str, tool_call: Any, options: Sequence[Any]) -> RequestPermissionResponse:
        own = session_id == self._acp_session_id
        if not own:
            logger.info("agent %s: a permission asked on a session under this one (%s)", self._profile.name, session_id)
        return await self._requests.permission(tool_call, options, own=own)

    async def form(self, message: str, mode: Any) -> AcceptElicitationResponse | DeclineElicitationResponse:
        return await self._requests.form(message, mode, acp_session_id=self._acp_session_id, turn=self._turn)

    async def update(self, session_id: str, update: Any) -> None:
        dumped = update.model_dump(exclude_none=True, by_alias=True)
        kind = str(dumped.get("sessionUpdate") or "")
        own = session_id == self._acp_session_id
        if kind in (UPDATE_CURRENT_MODE, UPDATE_COMMANDS):
            # About the session, between turns as well; a subagent's are its own.
            if own:
                await self._control.said(kind, dumped, self._turn)
            elif not self._acp_session_id:
                self._control.said_early(session_id, kind, dumped)
            return
        turn = self._turn
        if turn is None:
            return  # a replay on load, or something between turns
        self._requests.reported(dumped, own=own)
        if own:  # a subagent's calls are known, its turn is not this one
            await turn.take(dumped)

    # -- internals ----------------------------------------------------------------

    async def _send(self, turn: PromptTurn, blocks: Sequence[TextContentBlock | ImageContentBlock]) -> None:
        """The prompt's round trip; ends ``turn.future`` with the result or the failure."""
        assert self._conn is not None
        try:
            response = await self._conn.prompt(session_id=self._acp_session_id, prompt=list(blocks))
        except asyncio.CancelledError:
            raise
        except RequestError as exc:
            if exc.code == AUTH_REQUIRED_CODE:
                failure: Exception = not_logged_in(self._profile.name, exc)
            else:
                failure = AcpError(f"the adapter refused the prompt: {exc}")
        except ConnectionError as exc:
            self._dead = True
            failure = AcpProcessError(await self._death_detail("the adapter exited during a turn"))
            failure.__cause__ = exc
        except Exception as exc:  # noqa: BLE001 - whatever the connection raised, the turn ends with it
            failure = AcpProcessError(f"the prompt failed: {exc!r}")
        else:
            result = turn.finish(response.model_dump(exclude_none=True, by_alias=True))
            failed = self._adapter.failure_said(result.text) if result.usage is None else ""
            if not failed:
                result = await self._with_refusal_said(turn, result)
                if not turn.future.done():
                    turn.future.set_result(result)
                return
            failure = AcpError(f"the model call failed: {failed}")
        if not turn.future.done():
            turn.future.set_exception(failure)

    async def _say(self, text: str) -> None:
        """A note of the limits loop's, put to the turn in flight — where the
        adapter takes steering; elsewhere the turn runs out on its own."""
        if not await self.steer(text):
            logger.debug("agent %s: the adapter takes no steering; the note was not delivered", self._profile.name)

    async def _stop(self, turn: PromptTurn) -> None:
        """End a turn the engine gave up on: cancel it, and give the adapter a
        moment to say it ended; a turn still running after that poisons the
        session, since the next prompt would land on it."""
        await self._request_cancel()
        if not await self._settled(turn, CANCEL_SETTLE_S):
            self._poisoned = True

    async def _with_refusal_said(self, turn: PromptTurn, result: AcpResult) -> AcpResult:
        """A turn the runtime gave up over a tool use the engine refused, with
        nobody here having asked it to stop: the person reads which request it
        was, after whatever the model wrote, and every call still open ends
        failed — the refused one among them. Any other result is as it came."""
        said = None if self._cancel_requested else self._requests.refusal_ended(result)
        if said is None:
            return result
        now = asyncio.get_running_loop().time()
        for call_id, (tool, began) in list(turn.tool_started.items()):
            del turn.tool_started[call_id]
            await turn.notify(ToolFinished(call_id=call_id, tool=tool, is_error=True, duration_s=now - began))
        logger.info("agent %s: the runtime gave the turn up after a refused tool use (%s)", self._profile.name, said)
        return dataclasses.replace(result, text="\n\n".join(part for part in (result.text, said) if part))

    async def _request_cancel(self) -> None:
        self._cancel_requested = True
        self._requests.withdraw_questions()
        if self._conn is None:
            return
        try:
            await self._conn.cancel(session_id=self._acp_session_id)
        except Exception as exc:  # noqa: BLE001 - the process may already be gone
            logger.debug("cancel failed: %s", exc)

    @staticmethod
    async def _settled(turn: PromptTurn, timeout: float) -> bool:
        try:
            await asyncio.wait_for(asyncio.shield(turn.future), timeout)
        except asyncio.TimeoutError:
            return False
        except Exception:  # noqa: BLE001 - the turn's failure is its owner's; it did end
            pass
        return True

    async def _death_detail(self, base: str) -> str:
        detail = await self._process.exit_detail()
        return f"{base} ({detail})" if detail else base

    async def _note_session(self) -> None:
        """Note which adapter session the conversation is, and that it moved
        now — when it opens, and after each turn — then delete the one it was
        copied from: until the note names the copy, a later process would
        resume that one."""
        if await self._note_resume_id() and self._copied_from:
            copied_from, self._copied_from = self._copied_from, ""
            await self._delete_by_command(copied_from)

    async def _note_resume_id(self) -> bool:
        """Whether the session's id was noted. The turn's answer stands
        whatever the note does: one that could not be written is said, and the
        next process resumes what was noted before, or starts afresh."""
        if self._notes is None or not self._acp_session_id:
            return False
        try:
            await self._notes.note_resume_id(self._profile.name, self._session_id, self._acp_session_id)
        except Exception as exc:  # noqa: BLE001 - the session goes on; only a later process misses it
            logger.warning(
                "agent %s: session %s of conversation %s was not noted (%s); a later process starts afresh",
                self._profile.name, self._acp_session_id, self._session_id, exc,
            )
            return False
        return True

    async def _delete_by_command(self, acp_session_id: str) -> None:
        if self._delete_session is not None:
            await self._delete_session(acp_session_id)


class _EngineSide:
    """The ACP client the adapter talks to: the session's questions, answered
    by the session. Methods the engine does not offer — the file system, a
    terminal — are left out, which the connection answers as not found."""

    def __init__(self, session: AcpSession) -> None:
        self._session = session

    async def request_permission(self, options: Sequence[Any], session_id: str, tool_call: Any, **kwargs: Any) -> RequestPermissionResponse:
        return await self._session.permission(session_id, tool_call, options)

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        await self._session.update(session_id, update)

    async def create_elicitation(
        self, message: str, mode: Any, **kwargs: Any,
    ) -> AcceptElicitationResponse | DeclineElicitationResponse:
        return await self._session.form(message, mode)

    async def complete_elicitation(self, elicitation_id: str, **kwargs: Any) -> None:
        return None

    async def auth_status_update(self, state: str, accounts: Any = None, **kwargs: Any) -> None:
        return None  # what it says of the account, a refused request says too

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None

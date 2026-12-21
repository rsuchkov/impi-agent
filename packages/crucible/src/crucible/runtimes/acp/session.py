"""AcpSession: one conversation's ACP connection to an adapter process.

One session = one conversation = one adapter process with one ACP session open
in it. The engine is the ACP *client*: it opens the session (new, or resumed
from the id noted for the conversation — ``SessionNotes``, where the process
cannot write), sends each turn as a prompt,
answers the adapter's questions on the way — may this tool run, what does the
person say to a form the model put to them — and reads the turn's result off
the prompt's response. Only one turn runs at a time; the pool serialises the
rest.

With the profile's ``session_control`` on, the session hands its modes and
the adapter's own commands to the turns (``SessionModes``,
``CommandsAvailable``), takes a mode a client chooses (``set_mode``, noted
for the conversation beside the session's id and put back in a later
process), and passes a prompt that reads as a command to the adapter when
the call hands it as a person's (``as_command``); off, none of it, and such
a prompt is refused — as it is, on, from any other call. A mode in which the adapter asks
the engine nothing (``Adapter.asking_modes``) is said in the log as a warning.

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
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, cast

from acp import PROTOCOL_VERSION, Client, RequestError
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AcceptElicitationResponse,
    AcpMcpServer,
    AllowedOutcome,
    ClientCapabilities,
    DeclineElicitationResponse,
    DeniedOutcome,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    ElicitationFormSessionMode,
    HttpMcpServer,
    ImageContentBlock,
    Implementation,
    McpServerStdio,
    RequestPermissionResponse,
    SseMcpServer,
    SystemPrompt,
    TextContentBlock,
)

from crucible.confinement import ProcessScope
from crucible.ports.agent.confirmation import (
    BuiltinCall,
    BuiltinConfirmation,
    ConfirmOutcome,
)
from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.events import ToolFinished
from crucible.ports.agent.runtime import NO_DELTAS, Deltas, EventCallback, PromptImage
from crucible.ports.agent.session_control import (
    MODE_REFUSED_BY_RUNTIME,
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    MODE_REFUSED_UNKNOWN,
    RUNTIME_COMMANDS,
    SESSION_MODES,
    CommandsAvailable,
    ModeRefused,
    SessionModes,
    reads_as_command,
)
from crucible.ports.agent.session_notes import SessionNotes
from crucible.ports.agent.spec import SYSTEM_PROMPT_FILE
from crucible.ports.agent.ui import UiBridge, UiOutcome
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.errors import (
    AcpError,
    AcpProcessError,
    AcpSlashCommandRefused,
    AcpStalled,
    AcpTimeout,
    AcpUnavailable,
)
from crucible.runtimes.acp.events import (
    STOP_CANCELLED,
    STOP_END_TURN,
    UPDATE_COMMANDS,
    UPDATE_CURRENT_MODE,
    UPDATE_TOOL_CALL,
    UPDATE_TOOL_CALL_UPDATE,
    AcpResult,
    PromptTurn,
    call_changes,
    call_kind,
    call_locations,
    commands_of,
    modes_of,
)
from crucible.runtimes.acp.forms import form_questions
from crucible.runtimes.acp.permissions import (
    ALLOW_ONCE,
    choose_permission,
    is_engine_tool,
    tool_name,
)
from crucible.runtimes.acp.profiles import AcpProfile
from crucible.runtimes.common.cancellation import is_being_cancelled
from crucible.runtimes.common.limits import (
    ActiveClock,
    TurnLimits,
    TurnStalled,
    limit_turn,
)
from crucible.runtimes.common.process import RuntimeProcess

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
# What the engine calls itself to the adapter, and its version when the
# composition gave none.
CLIENT_NAME = "crucible"
UNVERSIONED = "0"
# A person writing into the running turn: an extension method an adapter
# answers when its ``_meta.steering.supported`` says so (standardisation pending).
STEERING_METHOD = "session/steering"
STEERING_INJECTED = "injected"
# The adapter's code for a session or a prompt it cannot run for want of a
# login, and what the engine says of it.
AUTH_REQUIRED_CODE = -32000
NOT_LOGGED_IN = "agent {agent} is not logged in on its runtime: log its account in, or hand it a key"
# How long an adapter that tells its own agent from the engine's by the commands
# a session lists is given to list them, and what is said when it runs its own.
COMMANDS_LISTED_S = 20.0
OWN_AGENT_REFUSED = (
    "agent {agent}: the runtime did not take the agent it was given ({why}); it would have run its own, "
    "with every tool it has"
)
# How long a cancelled prompt is given to come back before the session is
# given up on as unusable.
CANCEL_SETTLE_S = 5.0
# What the person reads when the runtime gave a turn up because the engine
# refused one of its tool uses: the request in the runtime's own words.
REFUSED_NOTE = 'I stopped here: "{title}" is not something this agent is allowed to do.'
# The same, for a call a person was to be asked about (``AcpProfile.builtins_to_confirm``)
# and that did not get a yes: why, by how asking ended.
UNCONFIRMED_NOTES = {
    ConfirmOutcome.DENIED: 'I stopped here: "{title}" was declined.',
    ConfirmOutcome.UNANSWERED: 'I stopped here: nobody answered whether "{title}" may run.',
    ConfirmOutcome.NO_APPROVER: 'I stopped here: "{title}" needs a person\'s yes, and there was nobody to ask.',
    ConfirmOutcome.NOBODY_WAITS: 'I stopped here: "{title}" needs a person\'s yes, and nobody waits on this turn.',
}
# The same, for a call a person was to be asked about that the runtime
# offered no way to allow just once.
NO_ALLOW_ONCE_NOTE = 'I stopped here: "{title}" needs a person\'s yes, and the runtime offered no way to allow it just once.'
# The argument by which an edit says it replaces every occurrence of its old
# text, not one (Claude Code's Edit).
REPLACE_ALL_ARG = "replace_all"
# The protocol's kinds of a tool call that change files: one that names no
# file it touches cannot be checked against the runtime's home.
WRITE_KINDS = ("edit", "delete", "move")
# JSON-RPC's code for a method nobody handles.
ERROR_METHOD_NOT_FOUND = -32601


# The SDK's logger, and the function on it that runs a notification's handler:
# what tells its record of a notification nobody handles from every other.
SDK_CONNECTION_LOGGER = "acp.connection"
_SDK_NOTIFICATION_RUNNER = "_run_notification"


class _UnhandledNotificationFilter(logging.Filter):
    """A notification of the runtime's own that the engine has no handler for
    (a quota update, say) is one JSON-RPC lets a client ignore; the SDK logs
    each as an error with a traceback, every turn. Those records go — told by
    where they were logged (the SDK's notification runner) and what failed
    (a method-not-found ``RequestError``), not by the message's words — and
    the method is noted at debug instead. Every other record passes."""

    def filter(self, record: logging.LogRecord) -> bool:
        failure = record.exc_info[1] if record.exc_info else None
        if (
            record.funcName == _SDK_NOTIFICATION_RUNNER
            and isinstance(failure, RequestError)
            and failure.code == ERROR_METHOD_NOT_FOUND
        ):
            logger.debug("a notification with no handler here, ignored: %s", record.args)
            return False
        return True


def quiet_unhandled_notifications() -> None:
    """Drop the SDK's error records of notifications the engine has no handler
    for (``_UnhandledNotificationFilter``) — installed once on its logger, by
    the first runtime built, however many are."""
    sdk = logging.getLogger(SDK_CONNECTION_LOGGER)
    if not any(isinstance(installed, _UnhandledNotificationFilter) for installed in sdk.filters):
        sdk.addFilter(_UnhandledNotificationFilter())


class _UnsafeWrite(Exception):
    """A tool use refused whatever the allowlist says: why, in a phrase."""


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
        # The runtime's own home: no tool use may write there, whatever the
        # allowlist says — what the runtime reads of its own lives there.
        self._home = home.resolve() if home is not None else None
        # The directory the session is opened in.
        self._cwd = cwd
        # Deletes a session by the program's own command, for a runtime with no
        # ``session/delete`` (``Adapter.delete_command``).
        self._delete_session = delete_session
        # The session this one was copied from, until the copy is noted: the
        # note names it still, so it is what a later process would go on from.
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
        # How a form the model puts to the person reaches them; None = no
        # person to ask, and the adapter is not told forms can be filled.
        self._ui = ui_bridge
        # The runtime's own names for the built-ins the profile allows: what a
        # permission request is answered from.
        self._allowed = frozenset(adapter.builtin_tools(profile.tools, skills=bool(profile.skills)))
        # The runtime's own names for the built-ins a person is asked about
        # before each call (``AcpProfile.builtins_to_confirm``) — asked only of a call the
        # allowlist permits — and whom they are asked through; None = nobody,
        # and such a call is refused.
        self._to_confirm = frozenset(adapter.builtin_tools(profile.builtins_to_confirm, skills=False))
        self._confirmation = confirmation
        # The questions up for a call of the turn's, withdrawn when the turn
        # is stopped (their requests are then answered as cancelled).
        self._asking: set[asyncio.Task[ConfirmOutcome]] = set()
        self._conn: ClientSideConnection | None = None
        self._acp_session_id = ""
        self._can_delete = False
        self._steering = False
        self._turn: PromptTurn | None = None
        self._clock = ActiveClock()
        self._closed = False
        # A turn stopped by the engine and not seen to end: the adapter may
        # still be running it, so no other turn goes to this session.
        self._poisoned = False
        # The connection ended under us: the process is gone.
        self._dead = False
        self.auth_state = ""
        # Every tool call the process reported during the turn, by its id, as
        # it started and was updated — of the conversation's session and of
        # any the runtime started under it (its subagents): a permission
        # request may name its call by the id alone.
        self._calls: dict[str, dict[str, Any]] = {}
        # What the person reads of a tool use the engine refused on the
        # conversation's session during the turn — the request in the
        # runtime's own words, in the note that says why — and whether the
        # engine asked to cancel the turn: a turn the runtime ends as
        # cancelled after the first and without the second was given up
        # because of the refusal.
        self._refused = ""
        self._refused_call = ""
        self._called_since = False
        self._cancel_requested = False
        # The mode a client chose for the conversation, as noted when the
        # session opened; the session's modes and the runtime's commands as
        # it last said them (None until it says), and which of the two the
        # turns have not been told since — told at the next turn's start when
        # they changed between turns.
        self._noted_mode = ""
        self._modes: SessionModes | None = None
        self._commands: CommandsAvailable | None = None
        self._untold: set[str] = set()
        # The commands listed for a session before its opening was answered,
        # by its id, and whether this session's have been listed.
        self._listed_early: dict[str, Any] = {}
        self._commands_listed = asyncio.Event()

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
        self._withdraw_questions()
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
        try:
            init = await conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(
                    terminal=False,
                    elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities()) if self._ui is not None else None,
                ),
                client_info=Implementation(name=CLIENT_NAME, version=self._version or UNVERSIONED),
            )
        except (RequestError, ConnectionError, OSError) as exc:
            raise AcpUnavailable(
                f"agent {self._profile.name}: the adapter did not answer the handshake ({await self._death_detail(str(exc))})"
            ) from exc
        response = init.model_dump(exclude_none=True, by_alias=True)
        caps: dict[str, Any] = response.get("agentCapabilities") or {}
        if self._engine_server is not None and not (caps.get("mcpCapabilities") or {}).get("http"):
            raise AcpUnavailable(
                f"agent {self._profile.name}: this adapter takes no MCP server over HTTP, so the engine's tools could not reach it"
            )
        session_caps: dict[str, Any] = caps.get("sessionCapabilities") or {}
        traits = self._adapter.traits
        if traits.takes_system_prompt and session_caps.get("systemPrompt") is None:
            raise AcpUnavailable(
                f"agent {self._profile.name}: this adapter takes no system prompt, so its SYSTEM.md could not be handed to it"
            )
        self._can_delete = session_caps.get("delete") is not None
        self._steering = _steering_supported(response, caps)
        servers: list[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio] = (
            [self._engine_server] if self._engine_server is not None else []
        )
        prompt = SystemPrompt(
            mode=self._profile.system_prompt_mode, content=[TextContentBlock(text=system_prompt_text(self._profile))],
        ) if traits.takes_system_prompt else None
        options = self._adapter.session_options(model=self._profile.model, thinking=self._profile.thinking)
        # The SDK's request methods take the request's _meta as their extra
        # keywords: spread, its keys are _meta's own; passed as field_meta=,
        # the whole of it lands under a key of that name, and the adapter,
        # finding no options it knows, runs with every default.
        meta = self._adapter.session_meta(sorted(self._allowed), self._kit)
        directories = self._adapter.additional_directories(self._kit) or None
        note = await self._notes.session_note(self._profile.name, self._session_id) if self._notes is not None else None
        remembered = note.resume_id if note is not None else ""
        self._noted_mode = note.session_mode if note is not None else ""
        # What a session is opened with, whichever way it is.
        opening: dict[str, Any] = {
            "cwd": str(self._cwd), "mcp_servers": servers, "additional_directories": directories,
            "system_prompt": prompt, "config_options": options if traits.takes_options else None, **meta,
        }
        if remembered:
            try:
                if traits.resumes_by_fork and session_caps.get("fork") is not None:
                    copy = await conn.fork_session(session_id=remembered, **opening)
                    self._open_as(copy.session_id, copy)
                    self._copied_from = remembered
                elif traits.resumes_by_fork:
                    raise RequestError.method_not_found("session/fork")
                elif session_caps.get("resume") is not None:
                    self._open_as(remembered, await conn.resume_session(session_id=remembered, **opening))
                elif caps.get("loadSession"):
                    # The history comes back as updates; no turn is in flight,
                    # so they are read as what they are — a replay.
                    self._open_as(remembered, await conn.load_session(session_id=remembered, **opening))
                else:
                    raise RequestError.method_not_found("session/resume")
            except RequestError as exc:
                if exc.code == AUTH_REQUIRED_CODE:
                    raise self._not_logged_in(exc) from exc
                logger.warning(
                    "agent %s: session %s could not be resumed (%s); the conversation starts afresh",
                    self._profile.name, remembered, exc,
                )
        if not self._acp_session_id:
            try:
                made = await conn.new_session(**opening)
            except RequestError as exc:
                if exc.code == AUTH_REQUIRED_CODE:
                    # Asked when the session opens by an adapter that checks
                    # the login then (Codex's), rather than at the prompt.
                    raise self._not_logged_in(exc) from exc
                raise AcpUnavailable(f"agent {self._profile.name}: the adapter refused a session: {exc}") from exc
            self._open_as(made.session_id, made)
        try:
            await self._check_agent_taken()
            if not traits.takes_options:
                await self._set_options(options)
        except AcpUnavailable:
            if self._copied_from and self._delete_session is not None:
                await self._delete_session(self._acp_session_id)  # a copy no note will ever name
            raise
        if self._acp_session_id != remembered:
            await self._note_resume_id()
        await self._restore_mode()

    def _open_as(self, session_id: str, response: Any) -> None:
        """The conversation's session is ``session_id``, as ``response`` opened it."""
        self._acp_session_id = session_id
        self._take_modes(response)
        if session_id in self._listed_early:
            self._take_commands(self._listed_early[session_id])
        self._listed_early.clear()

    def _not_logged_in(self, exc: RequestError) -> AcpUnavailable:
        logger.warning("agent %s: the adapter requires authentication: %s", self._profile.name, exc)
        return AcpUnavailable(NOT_LOGGED_IN.format(agent=self._profile.name))

    async def _check_agent_taken(self) -> None:
        """Refuse a session that runs the runtime's own agent instead of the
        one it was started with, where the commands it lists tell the two
        apart (``SessionTraits.own_agent_commands``) — and one that lists none
        in time, or an empty list, since nothing then says which it is."""
        own = self._adapter.traits.own_agent_commands
        if not own:
            return
        try:
            await asyncio.wait_for(self._commands_listed.wait(), COMMANDS_LISTED_S)
        except asyncio.TimeoutError:
            raise AcpUnavailable(OWN_AGENT_REFUSED.format(agent=self._profile.name, why="it listed no commands to tell by")) from None
        listed = {command.name for command in self._commands.commands} if self._commands is not None else set()
        if listed & own:
            raise AcpUnavailable(OWN_AGENT_REFUSED.format(agent=self._profile.name, why="its session lists the runtime's own commands"))

    async def _set_options(self, options: Sequence[Any]) -> None:
        """The session's options, one request each, for a runtime that takes
        none as a session opens. One it refuses is the profile's to change."""
        assert self._conn is not None
        for option in options:
            try:
                await self._conn.set_config_option(
                    config_id=option.config_id, session_id=self._acp_session_id, value=option.value,
                )
            except RequestError as exc:
                raise AcpUnavailable(
                    f"agent {self._profile.name}: the runtime refused {option.config_id} {option.value!r}: {exc}"
                ) from exc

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
        # What changed between turns — the modes the session opened in, the
        # commands the runtime listed meanwhile — goes out first.
        for kind in sorted(self._untold):
            await self._pass_to_turn(kind)
        self._calls.clear()
        self._refused = ""
        self._refused_call = ""
        self._called_since = False
        self._cancel_requested = False
        # This turn's accounting starts now. A wait already open (a gate
        # holding from just before the turn began) keeps holding.
        self._clock.begin_turn()
        blocks: list[TextContentBlock | ImageContentBlock] = [TextContentBlock(text=message)]
        blocks += [
            ImageContentBlock(data=base64.b64encode(image.data).decode("ascii"), mime_type=image.mime) for image in images
        ]
        sending = asyncio.ensure_future(self._send(turn, blocks))
        try:
            result = await limit_turn(turn.future, turn, limits, clock=self._clock, say=self._say)
            await turn.notify(turn.model_call_ended(result))
            await self._note_resume_id()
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
            if not sending.done():
                sending.cancel()

    async def forget(self) -> None:
        """Delete the conversation on the adapter's side, where its transcript
        is; the engine's note of it is the runtime's to forget (``reset``)."""
        if self._acp_session_id and self._can_delete and self._conn is not None:
            try:
                await self._conn.delete_session(session_id=self._acp_session_id)
            except RequestError as exc:
                logger.warning("agent %s: session %s was not deleted: %s", self._profile.name, self._acp_session_id, exc)

    # -- the session's modes ------------------------------------------------------

    async def set_mode(self, mode: str) -> SessionModes:
        """Put the session in ``mode``, one the runtime offers, and note it
        for the conversation. Raises ``ModeRefused``. The modes as they stand
        after are the answer; the turns are not told again of a change their
        caller already has."""
        name = self._profile.name
        if not self._profile.session_control:
            raise ModeRefused(MODE_REFUSED_OFF, f"agent {name}: runtime.session_control is off; its session's mode is not a client's to set")
        if self._conn is None or not self.usable or not self._acp_session_id:
            raise ModeRefused(MODE_REFUSED_NO_SESSION, f"agent {name}: no live session of this conversation")
        if self._modes is None or not self._modes.offers(mode):
            offered = ", ".join(m.id for m in self._modes.available) if self._modes is not None else ""
            raise ModeRefused(
                MODE_REFUSED_UNKNOWN, f"agent {name}: the runtime offers no mode {mode!r} here (it offers: {offered or 'none'})",
            )
        # Taken as set before the answer: the runtime may say the change
        # before it answers, and that is no change of its own.
        before, self._modes = self._modes, dataclasses.replace(self._modes, current=mode)
        try:
            await self._conn.set_session_mode(session_id=self._acp_session_id, mode_id=mode)
        except (RequestError, ConnectionError) as exc:
            self._modes = before
            raise ModeRefused(MODE_REFUSED_BY_RUNTIME, f"agent {name}: the runtime did not set mode {mode!r}: {exc}") from exc
        self._untold.discard(SESSION_MODES)
        await self._note_mode(mode)
        logger.info("agent %s: conversation %s put in mode %r by a client", name, self._session_id, mode)
        self._warn_if_unasked(mode, MODE_SET_BY_CLIENT)
        return self._modes

    def _take_modes(self, response: Any) -> None:
        """The modes a session's opening says it has, to be told the first turn."""
        dumped = response.model_dump(exclude_none=True, by_alias=True) if response is not None else {}
        self._modes = modes_of(dumped.get("modes"))
        if self._modes is not None:
            self._untold.add(SESSION_MODES)

    def _take_commands(self, listed: Any) -> None:
        self._commands = commands_of(listed)
        if self._commands.commands:
            self._commands_listed.set()
        self._untold.add(RUNTIME_COMMANDS)

    async def _restore_mode(self) -> None:
        """Put a session opened anew back in the mode a client chose for the
        conversation — with the setting on, and while the runtime offers it."""
        chosen = self._noted_mode
        if not chosen or not self._profile.session_control or self._modes is None or self._conn is None:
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
                await self._conn.set_session_mode(session_id=self._acp_session_id, mode_id=chosen)
            except RequestError as exc:
                self._modes = before
                logger.warning(
                    "agent %s: conversation %s could not be put back in mode %r (%s); it stays in %r",
                    self._profile.name, self._session_id, chosen, exc, before.current,
                )
                return
        logger.info("agent %s: conversation %s put back in mode %r", self._profile.name, self._session_id, chosen)
        self._warn_if_unasked(chosen, MODE_PUT_BACK)

    async def _session_changed(self, kind: str, update: Mapping[str, Any]) -> None:
        """The runtime said the session's mode changed, or listed its commands."""
        if kind == UPDATE_COMMANDS:
            self._take_commands(update.get("availableCommands"))
            await self._pass_to_turn(RUNTIME_COMMANDS)
            return
        mode = str(update.get("currentModeId") or "")
        if not mode or (self._modes is not None and self._modes.current == mode):
            return
        self._modes = dataclasses.replace(self._modes, current=mode) if self._modes is not None else SessionModes(current=mode)
        self._warn_if_unasked(mode, MODE_SET_BY_RUNTIME)
        await self._pass_to_turn(SESSION_MODES)

    async def _pass_to_turn(self, kind: str) -> None:
        """Tell the turn in flight what the session's modes or the runtime's
        commands are now — with the setting on; nobody is told otherwise.
        Between turns, the next turn is told."""
        if not self._profile.session_control:
            return
        turn = self._turn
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
        self._noted_mode = mode
        try:
            await self._notes.note_session_mode(self._profile.name, self._session_id, mode)
        except Exception as exc:  # noqa: BLE001 - the mode is set; only a later process misses it
            logger.warning(
                "agent %s: mode %r of conversation %s was not noted (%s); a later process starts without it",
                self._profile.name, mode, self._session_id, exc,
            )

    # -- the adapter's questions ---------------------------------------------------

    async def permission(self, session_id: str, tool_call: Any, options: Sequence[Any]) -> RequestPermissionResponse:
        """Whether a tool use may run, from the allowlist. A request may name
        its call by id alone: what the call is, is what it said when it
        started. One asked on a session the runtime started under the
        conversation's — a subagent's — is answered from the same allowlist:
        the process is the conversation's, whoever in it asks.

        A built-in the profile asks about (``AcpProfile.builtins_to_confirm``) and the
        allowlist permits is put to a person first, the turn's clock stopped
        meanwhile: their yes is allowed once (a window they open is the
        engine's to remember), anything else refused — and the turn stopped
        meanwhile answers the request as cancelled, the question withdrawn.
        Never allowed always: a request that offers no "allow once" is refused
        without asking."""
        asked = tool_call.model_dump(exclude_none=True, by_alias=True)
        call = {**self._calls.get(str(asked.get("toolCallId") or ""), {}), **asked}
        offered = [option.model_dump(exclude_none=True, by_alias=True) for option in options]
        name = tool_name(call, self._adapter)
        own = session_id == self._acp_session_id
        if not own:
            logger.info("agent %s: a permission asked on a session under this one (%s)", self._profile.name, session_id)
        allowed = self._allowed
        try:
            self._check_write_target(call)
        except _UnsafeWrite as unsafe:
            logger.warning("agent %s: tool %s %s; refused", self._profile.name, name, unsafe)
            allowed = frozenset()
        chosen = choose_permission(call, offered, allowed=allowed, adapter=self._adapter)
        kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        note = REFUSED_NOTE
        asks_a_person = name in self._to_confirm and not is_engine_tool(call, self._adapter) and str(kind).startswith("allow")
        if asks_a_person and kind != ALLOW_ONCE:
            # A person's yes is for this call: "always" would have the
            # adapter remember it past every window the person opened.
            logger.warning("agent %s: tool %s: the runtime offers no way to allow it once; refused unasked", self._profile.name, name)
            note = NO_ALLOW_ONCE_NOTE
            chosen = choose_permission(call, offered, allowed=frozenset(), adapter=self._adapter)
            kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        elif asks_a_person:
            try:
                outcome = await self._ask(name, call)
            except asyncio.CancelledError:
                if self._closed or is_being_cancelled():
                    raise
                logger.info("agent %s: tool %s: the turn was stopped while a person was asked; cancelled", self._profile.name, name)
                return RequestPermissionResponse(outcome=DeniedOutcome())
            logger.info("agent %s: tool %s: asked, %s", self._profile.name, name, outcome.name.lower())
            if outcome is not ConfirmOutcome.ALLOWED:
                note = UNCONFIRMED_NOTES[outcome]
                chosen = choose_permission(call, offered, allowed=frozenset(), adapter=self._adapter)
                kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        if own and (chosen is None or str(kind).startswith("reject")):
            self._refused = note.format(title=str(call.get("title") or name))
            self._refused_call, self._called_since = str(call.get("toolCallId") or ""), False
        if chosen is None:
            logger.warning("agent %s: tool %s: no option to answer with; denied", self._profile.name, name)
            return RequestPermissionResponse(outcome=DeniedOutcome())
        logger.info("agent %s: tool %s: %s", self._profile.name, name, kind)
        return RequestPermissionResponse(outcome=AllowedOutcome(option_id=chosen))

    async def _ask(self, name: str, call: Mapping[str, Any]) -> ConfirmOutcome:
        """Put a built-in call to a person and wait for how it ended, the
        turn's clock stopped meanwhile; nobody to ask (no way to, or a
        memoryless run with no conversation to ask in) is ``NO_APPROVER``.
        The question is the turn's: stopping the turn withdraws it
        (``CancelledError``)."""
        if self._confirmation is None or not self._session_id:
            return ConfirmOutcome.NO_APPROVER
        asking = asyncio.ensure_future(self._confirmation.confirm(
            self._profile.name, requested_call(name, call), runtime_session_id=self._session_id,
        ))
        self._asking.add(asking)
        try:
            async with self.pause_clock():
                return await asking
        finally:
            self._asking.discard(asking)

    def _withdraw_questions(self) -> None:
        for asking in list(self._asking):
            asking.cancel()

    async def form(self, message: str, mode: Any) -> AcceptElicitationResponse | DeclineElicitationResponse:
        """A form the adapter asks the person to fill. Put to them only when it
        is the model's, through a tool its allowlist names — a call of the
        turn in flight, of a tool the profile allows; the program's own
        questions (another model to fall back to, a file to fetch) are not
        the person's to answer here, and what the agent may do is the
        profile's to say. Each question is one card, the turn's clock stopped
        meanwhile; a question left unanswered declines the form, which the model
        is told as the person not answering."""
        turn = self._turn
        call_id = mode.tool_call_id if isinstance(mode, ElicitationFormSessionMode) else None
        started = turn.tool_started.get(call_id) if turn is not None and call_id else None
        if not isinstance(mode, ElicitationFormSessionMode) or mode.session_id != self._acp_session_id:
            logger.info("agent %s: a form not of this session; declined", self._profile.name)
            return DeclineElicitationResponse(action="decline")
        if started is None or started[0] not in self._allowed:
            logger.info("agent %s: a form of no tool the agent may use (%s); declined", self._profile.name, call_id or "none")
            return DeclineElicitationResponse(action="decline")
        questions = form_questions(message, mode.requested_schema)
        if self._ui is None or not self._session_id or not questions:
            logger.info("agent %s: tool %s: a form with no person or no question to put; declined", self._profile.name, started[0])
            return DeclineElicitationResponse(action="decline")
        content: dict[str, Any] = {}
        async with self.pause_clock():
            for question in questions:
                try:
                    outcome = await self._ui.request(self._session_id, question.request(f"{call_id}:{question.key}"))
                except Exception:
                    logger.exception("agent %s: the question could not be put; declined", self._profile.name)
                    outcome = UiOutcome(cancelled=True)
                value = question.answer(outcome)
                if value is None:
                    logger.info("agent %s: tool %s: the person did not answer", self._profile.name, started[0])
                    return DeclineElicitationResponse(action="decline")
                content[question.key] = value
        logger.info("agent %s: tool %s: answered", self._profile.name, started[0])
        return AcceptElicitationResponse(action="accept", content=content)

    def _check_write_target(self, call: Mapping[str, Any]) -> None:
        """Raise ``_UnsafeWrite`` for a call refused whatever the allowlist
        says: a file it names (its ``locations``, a relative one taken from
        the session's cwd) is in the runtime's home, or in the kit the engine
        laid out beside it — what the runtime reads as its own lives in both —
        or it is a write (its kind says so) that names no file, so where it
        writes cannot be told."""
        if self._home is None:
            return
        locations = call.get("locations")
        named = [location.get("path") for location in locations if isinstance(location, Mapping)] if isinstance(locations, list) else []
        paths = [path for path in named if isinstance(path, str) and path]
        targets = [(self._cwd / path).resolve() for path in paths]
        if any(target.is_relative_to(self._home) for target in targets):
            raise _UnsafeWrite("would write into the runtime's own home")
        if self._kit is not None and any(target.is_relative_to(self._kit.resolve()) for target in targets):
            raise _UnsafeWrite("would write into what the engine laid out for the runtime")
        if not paths and call.get("kind") in WRITE_KINDS:
            raise _UnsafeWrite("would write without saying where")

    async def update(self, session_id: str, update: Any) -> None:
        dumped = update.model_dump(exclude_none=True, by_alias=True)
        kind = dumped.get("sessionUpdate")
        if kind in (UPDATE_CURRENT_MODE, UPDATE_COMMANDS):
            # About the session, between turns as well; a subagent's are its own.
            if session_id == self._acp_session_id:
                await self._session_changed(str(kind), dumped)
            elif not self._acp_session_id and kind == UPDATE_COMMANDS:
                self._listed_early[session_id] = dumped.get("availableCommands")
            return
        turn = self._turn
        if turn is None:
            return  # a replay on load, or something between turns
        call_id = str(dumped.get("toolCallId") or "")
        if call_id and dumped.get("sessionUpdate") in (UPDATE_TOOL_CALL, UPDATE_TOOL_CALL_UPDATE):
            self._calls[call_id] = {**self._calls.get(call_id, {}), **dumped}
        if session_id != self._acp_session_id:
            return  # a subagent's: its calls are known, its turn is not this one
        if self._refused and dumped.get("sessionUpdate") == UPDATE_TOOL_CALL and call_id != self._refused_call:
            self._called_since = True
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
                # The adapter's own words say which: a sign-out, or an account
                # it will not bill (``data.reason``); the log keeps them.
                reason = exc.data.get("reason") if isinstance(exc.data, Mapping) else None
                logger.warning(
                    "agent %s: the adapter requires authentication: %s%s",
                    self._profile.name, exc, f" (reason: {reason})" if reason else "",
                )
                failure: Exception = AcpUnavailable(NOT_LOGGED_IN.format(agent=self._profile.name))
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
        """A turn that came to nothing after the engine refused one of its tool
        uses, with nobody here having asked it to stop, was given up because of
        the refusal: the runtime ended it as cancelled (Codex's adapter answers
        a refused write so), or on its own with neither a word nor another call
        after it (Antigravity's way).
        The person reads which request it was, in the runtime's own words,
        after whatever the model wrote, and every call still open ends failed
        — the refused one among them. Any other result is as it came."""
        silent = result.stop_reason == STOP_END_TURN and not result.text and not self._called_since
        given_up = result.stop_reason == STOP_CANCELLED or silent
        if not given_up or self._cancel_requested or not self._refused:
            return result
        now = asyncio.get_running_loop().time()
        for call_id, (tool, began) in list(turn.tool_started.items()):
            del turn.tool_started[call_id]
            await turn.notify(ToolFinished(call_id=call_id, tool=tool, is_error=True, duration_s=now - began))
        logger.info("agent %s: the runtime gave the turn up after a refused tool use (%s)", self._profile.name, self._refused)
        return dataclasses.replace(result, text="\n\n".join(part for part in (result.text, self._refused) if part))

    async def _request_cancel(self) -> None:
        self._cancel_requested = True
        self._withdraw_questions()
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

    async def _note_resume_id(self) -> None:
        """Note which adapter session the conversation is, and that it moved
        now — when it opens, and after each turn. The turn's answer stands
        whatever the note does: one that could not be written is said, and
        the next process opens a fresh session. Noted, the session this one was
        copied from is deleted."""
        if self._notes is None or not self._acp_session_id:
            return
        try:
            await self._notes.note_resume_id(self._profile.name, self._session_id, self._acp_session_id)
        except Exception as exc:  # noqa: BLE001 - the session goes on; only a later process misses it
            logger.warning(
                "agent %s: session %s of conversation %s was not noted (%s); a later process starts afresh",
                self._profile.name, self._acp_session_id, self._session_id, exc,
            )
            return
        if self._copied_from and self._delete_session is not None:
            copied_from, self._copied_from = self._copied_from, ""
            await self._delete_session(copied_from)


def requested_call(name: str, call: Mapping[str, Any]) -> BuiltinCall:
    """A permission request's call (merged with what the call said when it
    started) as the port tells it: its input, kind, title and files, the
    changes its content shows — the adapter may send them with the call and
    not with the request, and its files may name more than its changes do —
    and the command it runs, for one that runs one."""
    raw = call.get("rawInput")
    args = dict(raw) if isinstance(raw, Mapping) else {}
    changes = call_changes(call.get("content"))
    if args.get(REPLACE_ALL_ARG) is True:
        # An edit that replaces every occurrence (Claude Code's Edit says so
        # in its input): its diff shows one.
        changes = tuple(dataclasses.replace(change, every_occurrence=True) for change in changes)
    command = args.get("command")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    return BuiltinCall(
        tool=name, args=args, kind=call_kind(call.get("kind")), title=str(call.get("title") or ""),
        locations=call_locations(call), changes=changes, command=command if isinstance(command, str) else "",
    )


def _steering_supported(response: Mapping[str, Any], caps: Mapping[str, Any]) -> bool:
    for meta in (response.get("_meta"), caps.get("_meta")):
        steering = meta.get("steering") if isinstance(meta, Mapping) else None
        if isinstance(steering, Mapping) and steering.get("supported") is True:
            return True
    return False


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
        self._session.auth_state = state

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None

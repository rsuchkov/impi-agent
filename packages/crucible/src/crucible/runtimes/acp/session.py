"""AcpSession: one conversation's ACP connection to an adapter process.

One session = one conversation = one adapter process with one ACP session open
in it. The engine is the ACP *client*: it opens the session (new, or resumed
from the id it remembered for the conversation), sends each turn as a prompt,
answers the adapter's questions on the way — may this tool run, what does the
person say to a form the model put to them — and reads the turn's result off
the prompt's response. Only one turn runs at a time; the pool serialises the
rest.

The engine's tools reach the model through the tool server, as an MCP server
the session is told about (``engine_server``): the HTTP door pi's bridge posts
to, past the same token, session and proof. The adapter hands that server on
to the runtime over its own stdio, so none of it is in the process's
environment.
"""

import asyncio
import base64
import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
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
from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.runtime import EventCallback, PromptImage
from crucible.ports.agent.spec import SYSTEM_PROMPT_FILE
from crucible.ports.agent.ui import UiBridge, UiOutcome
from crucible.private_files import private_dir, write_private
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.errors import (
    AcpError,
    AcpProcessError,
    AcpSlashCommandRefused,
    AcpStalled,
    AcpTimeout,
    AcpUnavailable,
)
from crucible.runtimes.acp.events import AcpResult, PromptTurn
from crucible.runtimes.acp.forms import form_questions
from crucible.runtimes.acp.permissions import choose_permission, tool_name
from crucible.runtimes.acp.profiles import AcpProfile
from crucible.runtimes.common.limits import (
    ActiveClock,
    TurnLimits,
    TurnStalled,
    limit_turn,
)
from crucible.runtimes.common.process import RuntimeProcess

logger = logging.getLogger(__name__)


def is_slash_command(text: str) -> bool:
    """Whether the program reads ``text`` as a command of its own — a slash
    command, the adapter's or Claude Code's — rather than a message to the
    model: as the adapter does, past the leading whitespace."""
    return text.lstrip().startswith("/")

# The engine's note of which ACP session a conversation is, in the
# conversation's memory directory: the adapter keeps the transcript itself,
# and this is how the next process finds it.
SESSION_MAP_FILE = "acp-session.json"
# What the engine calls itself to the adapter, and its version when the
# composition gave none.
CLIENT_NAME = "crucible"
UNVERSIONED = "0"
# A person writing into the running turn: an extension method both adapters
# answer when their ``_meta.steering.supported`` says so (standardisation pending).
STEERING_METHOD = "session/steering"
STEERING_INJECTED = "injected"
# The adapter's code for a prompt it cannot run for want of a login.
AUTH_REQUIRED_CODE = -32000
# How long a cancelled prompt is given to come back before the session is
# given up on as unusable.
CANCEL_SETTLE_S = 5.0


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
        memory_dir: Path | None,
        cwd: Path,
        skills_kit: Path | None = None,
        process_scope: ProcessScope | None = None,
        version: str = "",
        engine_server: HttpMcpServer | None = None,
        proof_session_id: str = "",
        ui_bridge: UiBridge | None = None,
    ) -> None:
        self._process = process
        self._profile = profile
        self._adapter = adapter
        # The agent's skills as the runtime's own kit, built by the
        # adapter in the engine's directory; None when it has none.
        self._skills_kit = skills_kit
        # The engine's id for the conversation ("" for a memoryless run): what
        # the tool service is told the call is for.
        self._session_id = session_id
        self._memory_dir = memory_dir
        self._cwd = cwd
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
        if is_slash_command(text):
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
        if session_caps.get("systemPrompt") is None:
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
        )
        options = self._adapter.session_options(model=self._profile.model, thinking=self._profile.thinking)
        # The SDK's request methods take the request's _meta as their extra
        # keywords: spread, its keys are _meta's own; passed as field_meta=,
        # the whole of it lands under a key of that name, and the adapter,
        # finding no options it knows, runs with every default.
        meta = self._adapter.session_meta(sorted(self._allowed), self._skills_kit)
        remembered = self._remembered()
        if remembered:
            try:
                if session_caps.get("resume") is not None:
                    await conn.resume_session(
                        session_id=remembered, cwd=str(self._cwd), mcp_servers=servers,
                        system_prompt=prompt, config_options=options, **meta,
                    )
                elif caps.get("loadSession"):
                    # The history comes back as updates; no turn is in flight,
                    # so they are read as what they are — a replay.
                    await conn.load_session(
                        cwd=str(self._cwd), session_id=remembered, mcp_servers=servers,
                        system_prompt=prompt, config_options=options, **meta,
                    )
                else:
                    raise RequestError.method_not_found("session/resume")
                self._acp_session_id = remembered
            except RequestError as exc:
                logger.warning(
                    "agent %s: session %s could not be resumed (%s); the conversation starts afresh",
                    self._profile.name, remembered, exc,
                )
        if not self._acp_session_id:
            try:
                made = await conn.new_session(
                    cwd=str(self._cwd), mcp_servers=servers, system_prompt=prompt, config_options=options, **meta,
                )
            except RequestError as exc:
                raise AcpUnavailable(f"agent {self._profile.name}: the adapter refused a session: {exc}") from exc
            self._acp_session_id = made.session_id
            self._remember()

    async def prompt(
        self, message: str, *, limits: TurnLimits, images: Sequence[PromptImage] = (),
        on_event: EventCallback | None = None,
    ) -> AcpResult:
        if self._closed:
            raise AcpProcessError("Session is closed")
        if self._poisoned:
            raise AcpProcessError("Session is poisoned after a timeout; discard it and spawn a fresh one")
        if self._turn is not None:
            raise RuntimeError("A turn is already in flight on this session")
        if is_slash_command(message):
            raise AcpSlashCommandRefused(
                f"agent {self._profile.name}: a prompt starting with '/' would be the program's own command, "
                "not a message to the model; refused"
            )
        turn = PromptTurn(self._adapter, on_event)
        self._turn = turn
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
            self._remember()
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
        is, and the engine's note of it."""
        if self._acp_session_id and self._can_delete and self._conn is not None:
            try:
                await self._conn.delete_session(session_id=self._acp_session_id)
            except RequestError as exc:
                logger.warning("agent %s: session %s was not deleted: %s", self._profile.name, self._acp_session_id, exc)
        if self._memory_dir is not None:
            (self._memory_dir / SESSION_MAP_FILE).unlink(missing_ok=True)

    # -- the adapter's questions ---------------------------------------------------

    async def permission(self, session_id: str, tool_call: Any, options: Sequence[Any]) -> RequestPermissionResponse:
        call = tool_call.model_dump(exclude_none=True, by_alias=True)
        offered = [option.model_dump(exclude_none=True, by_alias=True) for option in options]
        name = tool_name(call, self._adapter)
        if session_id != self._acp_session_id:
            logger.warning("agent %s: a permission asked for another session (%s); denied", self._profile.name, session_id)
            return RequestPermissionResponse(outcome=DeniedOutcome())
        chosen = choose_permission(call, offered, allowed=self._allowed, adapter=self._adapter)
        if chosen is None:
            logger.warning("agent %s: tool %s: no option to answer with; denied", self._profile.name, name)
            return RequestPermissionResponse(outcome=DeniedOutcome())
        kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        logger.info("agent %s: tool %s: %s", self._profile.name, name, kind)
        return RequestPermissionResponse(outcome=AllowedOutcome(option_id=chosen))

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

    async def update(self, session_id: str, update: Any) -> None:
        turn = self._turn
        if turn is None or session_id != self._acp_session_id:
            return  # a replay on load, or something between turns
        await turn.take(update.model_dump(exclude_none=True, by_alias=True))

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
                failure: Exception = AcpUnavailable(
                    f"agent {self._profile.name} is not logged in on its runtime: log its account in, or hand it a key"
                )
            else:
                failure = AcpError(f"the adapter refused the prompt: {exc}")
        except ConnectionError as exc:
            self._dead = True
            failure = AcpProcessError(await self._death_detail("the adapter exited during a turn"))
            failure.__cause__ = exc
        except Exception as exc:  # noqa: BLE001 - whatever the connection raised, the turn ends with it
            failure = AcpProcessError(f"the prompt failed: {exc!r}")
        else:
            if not turn.future.done():
                turn.future.set_result(turn.finish(response.model_dump(exclude_none=True, by_alias=True)))
            return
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

    async def _request_cancel(self) -> None:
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

    def _remembered(self) -> str:
        if self._memory_dir is None:
            return ""
        try:
            noted = json.loads((self._memory_dir / SESSION_MAP_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str(noted.get("sessionId") or "") if isinstance(noted, dict) else ""

    def _remember(self) -> None:
        """Note which adapter session the conversation is, in its memory
        directory — which the process may write, so a link planted where the
        note goes is refused rather than written through (OSError)."""
        if self._memory_dir is None or not self._acp_session_id:
            return
        write_private(private_dir(self._memory_dir) / SESSION_MAP_FILE, json.dumps({
            "sessionId": self._acp_session_id,
            "cwd": str(self._cwd),
            "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }))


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

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ToolRunner: a tool call, from "this agent, this conversation, this tool"
to the answer the model reads — behind every door there is.

The doors differ in how a call reaches them — a post to the tool's own route,
or MCP's ``tools/call`` — and each learns who is calling the same way, from a
token and a session proof. What comes after is the same, and lives here once: the agent's allowlist, the
conversation's own set, the capabilities of the gateway the conversation is
in, the confirmation a tool declares (asked through the one gate the
composition wired, with the turn's clock paused), the tool's run shielded from
a caller that hangs up, the notes the engine puts beside a result, and the
``ToolCalled`` the telemetry gets. Its words are ``crucible.ports.tool_service``.
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crucible.approvals.ports import AllowedWith, NotAsked, ToolApproving
from crucible.confinement import Mechanism
from crucible.ports.agent.confirmation import (
    BuiltinCall,
    BuiltinConfirmation,
    ConfirmOutcome,
)
from crucible.ports.agent.runtime import TurnClock
from crucible.ports.attachments import ReceivedFiles
from crucible.ports.chat.admin import ChatAdmin
from crucible.ports.chat.directory import AgentDirectory, EntitledDirectory
from crucible.ports.chat.files import FileService
from crucible.ports.chat.interactions import InteractionService
from crucible.ports.chat.reading import MessageReader
from crucible.ports.chat.types import CallPreview, CannotRun
from crucible.ports.connections import ConnectionAccessFactory
from crucible.ports.conversation import ConversationResolver, SessionConversation
from crucible.ports.delegation import DelegationService, parent_turn_of
from crucible.ports.stash import Stash
from crucible.ports.tasks import TaskService
from crucible.ports.telemetry import (
    CONTENT_LEVELS,
    CONTENT_NONE,
    CONTENT_TEXT,
    Telemetry,
    ToolCalled,
    content_text,
)
from crucible.ports.tool_policy import (
    Pass,
    Refuse,
    Replace,
    Rewrite,
    ToolCall,
    ToolCallPolicy,
)
from crucible.ports.tool_service import (
    OUTCOME_ABANDONED,
    OUTCOME_ANSWERS_REFUSED,
    OUTCOME_CALL_REFUSED,
    OUTCOME_CANNOT_RUN,
    OUTCOME_CRASHED,
    OUTCOME_DENIED,
    OUTCOME_ERROR,
    OUTCOME_NO_APPROVER,
    OUTCOME_NOBODY_WAITS,
    OUTCOME_NOT_ALLOWED,
    OUTCOME_NOT_ASKED,
    OUTCOME_NOT_IN_CONVERSATION,
    OUTCOME_NOT_READ_ONLY,
    OUTCOME_NOT_THROUGH_GATEWAY,
    OUTCOME_OK,
    OUTCOME_RESULT_REFUSED,
    OUTCOME_UNANSWERED,
    OUTCOME_UNCONFIRMABLE,
    OUTCOME_UNKNOWN_TOOL,
    DeclaredTool,
    ToolAnswer,
)
from crucible.ports.turn import TurnScopes
from crucible.tools.base import (
    CAP_CONFIRMATION,
    SPEAKS_TO_USER_NOTE,
    UNTRUSTED_NOTE,
    Describing,
    Tool,
    ToolContext,
    ToolError,
    Untrusted,
)
from crucible.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# What the model is told when a confirmation does not end in a yes. Several
# sentences rather than one, because they call for different next steps: a
# person's no is final for this call; a person's silence is not a no — the
# model may raise it when they are back, or carry on with what needs no
# approval; nobody to ask is a fact about where the agent runs; a turn nobody
# waits in ends with what it needed said. A gate that
# cannot tell these apart teaches the model to read every absence as a refusal.
# Every refusal says the two things a model gets wrong when left to guess:
# that the call did not run, and what to do next. A bare "declined" has been
# answered with "done" to the person who had just said no.
DECLINED_ERROR = (
    "declined by the user, so the call did not run and nothing was done. That is "
    "final for this call: do not retry it, and tell the user it was not done"
)
UNANSWERED_ERROR = (
    "nobody answered the confirmation in time, so the call did not run and nothing "
    "was done. That is not a refusal: do not retry it now, but either tell the user you need their "
    "approval and ask them to say so when they are back, or go on with what "
    "does not need it"
)
NO_APPROVER_ERROR = (
    "cannot be confirmed here: there is nobody to ask. Tell the user, and do not retry"
)
# A turn nobody waits in (``TurnRequest.nobody_waits``): the call needs a
# person's yes and none can be had before the turn ends — the one who runs
# the turn takes the question to a person and continues afterwards.
NOBODY_WAITS_ERROR = (
    "needs a person's confirmation, and nobody can be asked in this turn, so the "
    "call did not run. Do not retry it now: say in your answer what you wanted to "
    "do and why, and finish"
)
_REFUSALS = {
    ConfirmOutcome.DENIED: (OUTCOME_DENIED, DECLINED_ERROR),
    ConfirmOutcome.UNANSWERED: (OUTCOME_UNANSWERED, UNANSWERED_ERROR),
    ConfirmOutcome.NO_APPROVER: (OUTCOME_NO_APPROVER, NO_APPROVER_ERROR),
    ConfirmOutcome.NOBODY_WAITS: (OUTCOME_NOBODY_WAITS, NOBODY_WAITS_ERROR),
}
# The gate's own refusal, with its reason: nobody was asked, so there is no
# person to come back to — the model tells the user and stops.
NOT_ASKED_ERROR = "not asked: {reason}. Tell the user, and do not retry"
ANSWERS_REFUSED_ERROR = "refused with what the person chose on the card: {reason}. Tell the user"
POLICY_REFUSED_ERROR = "refused: {reason}. Do not retry the same call"
RESULT_REFUSED_ERROR = "the result was withheld: {reason}. The call itself ran; do not repeat it"
# The tool itself found the call impossible as asked (``Describing`` answered
# ``CannotRun``): nobody was shown a card; the model hears what is missing.
CANNOT_RUN_ERROR = "cannot run: {reason}. Tell the user what is missing; do not retry the same call"
# A tool the agent has and this conversation does not: said so, because the
# model may have read the tool's name somewhere and there is nothing to retry.
NOT_IN_CONVERSATION_ERROR = "not available in this conversation"
# The agent has the tool, but not through the gateway this conversation is in: a
# channel-admin tool asked for from a chat without channel administration.
NOT_THROUGH_GATEWAY_ERROR = "not available through this gateway"
UNKNOWN_TOOL_ERROR = "unknown tool"
FORBIDDEN_ERROR = "forbidden"
UNCONFIRMABLE_ERROR = "cannot be confirmed here"
ABANDONED_ERROR = "abandoned by the caller"
# A tool's own call of one that changes something, asks someone or reaches
# someone: that is a call the model makes itself, where it is seen.
NOT_READ_ONLY_ERROR = "this tool can only be called directly, not from another tool"
INTERNAL_TOOL_ERROR = "internal tool error"


class _CallFacts:
    """What a call leaves for the telemetry as it is served: the agent, the
    tool, the conversation it resolved to and how it ended."""

    def __init__(self, agent: str, *, parent_engine_call_id: str = "") -> None:
        self.agent = agent
        # The engine's own id for the call, so a call made from it can name it.
        self.engine_call_id = uuid.uuid4().hex[:16]
        self.parent_engine_call_id = parent_engine_call_id
        self.tool: Tool | None = None
        self.conversation: SessionConversation | None = None
        self.turn_id = ""
        self.parent_turn_id = ""
        self.args = ""  # the call's arguments, when the telemetry carries content


def _log_if_orphaned(task: "asyncio.Future[Any]") -> None:
    """A tool that failed after its caller hung up has nobody to tell; say so
    in the log rather than let asyncio complain about an unread exception."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None and not isinstance(exc, ToolError):
        logger.warning("a tool failed after its caller had gone: %r", exc)


def _refused(outcome: str, error: str) -> ToolAnswer:
    return ToolAnswer(error=error, outcome=outcome)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conversation_tools(
    allowlists: Mapping[str, frozenset[str]], session_allowlists: Mapping[str, frozenset[str]],
    agent: str, runtime_session_id: str,
) -> frozenset[str]:
    """The tools a conversation may call: its own set when it has one (within
    its agent's), else its agent's. The one rule the runner serves calls by
    and a flow asks before it points a turn at a tool."""
    scoped = session_allowlists.get(runtime_session_id) if runtime_session_id else None
    if scoped is not None:
        return scoped & allowlists.get(agent, frozenset())
    return allowlists.get(agent, frozenset())


class ToolRunner:
    """The engine's tools over the deployment's registry and the live engine
    state a tool runs against. One for the whole engine; every door hands its
    calls here."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        directory: AgentDirectory,
        admins: Mapping[str, ChatAdmin],
        allowlists: Mapping[str, frozenset[str]],  # agent name -> allowed tool names
        gateway_admins: Mapping[str, Mapping[str, ChatAdmin | None]] | None = None,
        gateway_caps: Mapping[str, Mapping[str, frozenset[str]]] | None = None,
        session_allowlists: Mapping[str, frozenset[str]] | None = None,
        tool_configs: Mapping[str, Any] | None = None,  # tool name -> its config
        interaction_svc: InteractionService | None = None,
        file_svc: FileService | None = None,
        confinement_mechanism: Mechanism | None = None,
        reader_svc: MessageReader | None = None,
        task_svc: TaskService | None = None,
        delegation_svc: DelegationService | None = None,
        conversation_resolver: ConversationResolver | None = None,
        received_files_for: Callable[[Path], ReceivedFiles] | None = None,
        stash_for: Callable[[Path], Stash] | None = None,
        connections: ConnectionAccessFactory | None = None,
        tool_gate: ToolApproving | None = None,
        builtin_confirmation: BuiltinConfirmation | None = None,
        builtins_to_confirm: Mapping[str, frozenset[str]] | None = None,
        clock: TurnClock | None = None,
        turns: TurnScopes | None = None,
        telemetry: Telemetry | None = None,
        telemetry_content: str = CONTENT_NONE,
        call_policies: Sequence[ToolCallPolicy] = (),
    ) -> None:
        # The application's rules over every call, in order (``ports.tool_policy``):
        # asked before a call is described or asked about, and of its result.
        self._call_policies = tuple(call_policies)
        self._registry = registry
        self._directory = directory
        self._admins = admins
        # By gateway, when the agent has several: a call is served with the
        # admin client and within the capabilities of the gateway the
        # conversation is in, not the best of the agent's.
        self._gateway_admins = gateway_admins or {}
        self._gateway_caps = gateway_caps or {}
        self._allowlists = allowlists
        # The second check, behind the agent's: a conversation entitled to fewer
        # tools than its agent has an entry here (runtime session id -> its
        # tools), kept current by whoever builds the conversation's profile.
        # Checked once the session id is believed, so a process cannot step
        # out of its conversation's set by naming another conversation. Held
        # by reference, like `allowlists`: the mapping is empty when the runner
        # is built and filled as conversations start, so `or {}` here would
        # quietly swap it for one nobody writes to.
        self._session_allowlists: Mapping[str, frozenset[str]] = (
            session_allowlists if session_allowlists is not None else {}
        )
        self._tool_configs = tool_configs or {}
        self._interaction_svc = interaction_svc
        self._file_svc = file_svc
        self._confinement_mechanism = confinement_mechanism
        self._reader_svc = reader_svc
        self._task_svc = task_svc
        self._delegation_svc = delegation_svc
        # Which conversation a call runs inside, asked once per call with the
        # calling agent and its proven session (ports/conversation.py): a plain
        # callable, so the tool layer never imports the store.
        self._conversation_resolver = conversation_resolver
        self._telemetry = telemetry  # where a call's ToolCalled goes (None = nobody listens)
        if telemetry_content not in CONTENT_LEVELS:
            raise ValueError(f"telemetry_content must be one of {', '.join(CONTENT_LEVELS)}, not {telemetry_content!r}")
        self._telemetry_content = telemetry_content
        # The files a conversation received, by its files directory (the
        # attachment store's record); None when nothing keeps attachments.
        self._received_files_for = received_files_for
        # A conversation's stash, by its files directory, kept beside what it
        # received; None when nothing keeps attachments.
        self._stash_for = stash_for
        # The connected accounts of the person a call's turn acts for.
        self._connections = connections
        # Asks a human before a tool that declares it runs — the only gate there
        # is; see interactions/toolgate.py for why it has to live here.
        self._tool_gate = tool_gate
        # Asks a human before a built-in tool of the runtime's runs, for the
        # runtime's tool extension that holds the call until it answers; and,
        # by agent, the built-ins its profile has asked about (held by
        # reference, like `allowlists`: a reload rewrites it). None = nobody
        # to ask, and every such call is refused.
        self._builtin_confirmation = builtin_confirmation
        self._builtins_to_confirm: Mapping[str, frozenset[str]] = builtins_to_confirm if builtins_to_confirm is not None else {}
        # Pauses the calling turn's timeout while the gate waits: the person
        # deciding is not the runtime being stuck. None = the turn keeps counting.
        self._clock = clock
        # Where the turn running on a session keeps what is its alone; a tool
        # finds it through the session id its call carries.
        self._turns = turns

    @property
    def names(self) -> list[str]:
        """Every tool the registry holds, allowed to anyone or not."""
        return self._registry.names()

    def refuse(self, agent: str, name: str, *, outcome: str, error: str) -> ToolAnswer:
        """A refusal a door made before the call reached the service — no
        token, no proof — filed for the telemetry as the runner files its own
        calls, so every attempt at a tool is counted in one place. ``agent``
        is "" when the door could not say whose the call was."""
        answer = ToolAnswer(error=error, outcome=outcome)
        self._record(agent, name, answer, None, started=time.monotonic(), started_at=_now())
        return answer

    # -- what a door asks ---------------------------------------------------------

    def declared(self, agent: str, runtime_session_id: str) -> Sequence[DeclaredTool]:
        allowed = self._allowed(agent, runtime_session_id)
        return tuple(
            DeclaredTool(
                name=str(entry["name"]), description=str(entry["description"]),
                parameters=entry["parameters"], destructive=bool(entry["destructive"]),
            )
            for entry in self._registry.manifest(tuple(name for name in self._registry.names() if name in allowed))
        )

    def _allowed(self, agent: str, runtime_session_id: str) -> frozenset[str]:
        return conversation_tools(self._allowlists, self._session_allowlists, agent, runtime_session_id)

    async def confirm_builtin(self, agent: str, runtime_session_id: str, call: BuiltinCall) -> ToolAnswer:
        """Ask a person whether a built-in call of the runtime's may run — the
        door a runtime's tool extension holds such a call at. Only a built-in
        the agent's profile asks about (``AgentSpec.builtins_to_confirm``) is asked about,
        the turn's timeout paused meanwhile — where a card can be answered is
        the port's to judge, for every runtime alike; OK for a yes, otherwise
        the refusal the model reads, in the words a typed tool's gets."""
        if call.tool not in self._builtins_to_confirm.get(agent, frozenset()):
            logger.warning("agent %s asked about built-in %s, which its profile does not ask about; refused", agent, call.tool)
            return _refused(OUTCOME_NOT_ALLOWED, FORBIDDEN_ERROR)
        if self._builtin_confirmation is None:
            logger.warning("built-in %s of agent %s needs a confirmation and there is nobody to ask", call.tool, agent)
            return _refused(OUTCOME_UNCONFIRMABLE, UNCONFIRMABLE_ERROR)
        pause = self._clock.human_wait(runtime_session_id) if self._clock is not None else contextlib.nullcontext()
        async with pause:
            outcome = await self._builtin_confirmation.confirm(agent, call, runtime_session_id=runtime_session_id)
        logger.info("built-in %s of agent %s: asked, %s", call.tool, agent, outcome.name.lower())
        if outcome is not ConfirmOutcome.ALLOWED:
            word, error = _REFUSALS[outcome]
            return _refused(word, error)
        return ToolAnswer()

    async def call(
        self, agent: str, runtime_session_id: str, name: str, args: Mapping[str, Any],
        *, abandoned: Callable[[], bool] | None = None,
    ) -> ToolAnswer:
        """Serve the call and tell the telemetry how it went. ``abandoned`` is
        the door's word that the caller has gone (a connection closed while a
        card was up): an approved call for nobody is not run."""
        return await self._call(agent, runtime_session_id, name, args, abandoned=abandoned)

    async def _call(
        self, agent: str, runtime_session_id: str, name: str, args: Mapping[str, Any],
        *, abandoned: Callable[[], bool] | None, parent_engine_call_id: str = "",
    ) -> ToolAnswer:
        started = time.monotonic()
        started_at = _now()
        facts = _CallFacts(agent, parent_engine_call_id=parent_engine_call_id)
        answer = await self._serve(agent, runtime_session_id, name, dict(args), facts, abandoned)
        self._record(agent, name, answer, facts, started=started, started_at=started_at)
        return answer

    def _nested_declared(self, agent: str, runtime_session_id: str) -> tuple[DeclaredTool, ...]:
        """What a tool's own call may name: the conversation's tools that only read."""
        return tuple(
            declared for declared in self.declared(agent, runtime_session_id)
            if (tool := self._registry.get(declared.name)) is not None and _callable_by_a_tool(tool)
        )

    def _record(
        self, agent: str, name: str, answer: ToolAnswer, facts: "_CallFacts | None", *, started: float, started_at: str,
    ) -> None:
        if self._telemetry is None:
            return
        conversation = facts.conversation if facts is not None else None
        tool = facts.tool if facts is not None else None
        try:
            self._telemetry.record(ToolCalled(
                agent=agent, tool=name,
                conversation_id=conversation.conversation_id if conversation is not None else "",
                user_id=conversation.user_id if conversation is not None else "",
                gateway=conversation.gateway if conversation is not None else "",
                outcome=answer.outcome, duration_s=time.monotonic() - started,
                confirmed=bool(tool.requires_confirmation) if tool is not None else False,
                turn_id=facts.turn_id if facts is not None else "", started_at=started_at,
                parent_turn_id=facts.parent_turn_id if facts is not None else "", args=facts.args if facts is not None else "",
                engine_call_id=facts.engine_call_id if facts is not None else "",
                parent_engine_call_id=facts.parent_engine_call_id if facts is not None else "",
            ))
        except Exception:  # noqa: BLE001 - telemetry must never cost the call
            logger.warning("telemetry failed to record a tool call", exc_info=True)

    async def _serve(
        self, agent: str, runtime_session_id: str, name: str, args: dict[str, Any],
        facts: _CallFacts, abandoned: Callable[[], bool] | None,
    ) -> ToolAnswer:
        tool = self._registry.get(name)
        if tool is None:
            return _refused(OUTCOME_UNKNOWN_TOOL, UNKNOWN_TOOL_ERROR)
        facts.tool = tool

        # A believed caller is authorized for ONLY the tools in that agent's
        # allowlist. The per-agent manifest gates what the runtime advertises,
        # but this is the enforced gate — otherwise any agent with a door open
        # could call any tool.
        if name not in self._allowlists.get(agent, frozenset()):
            return _refused(OUTCOME_NOT_ALLOWED, FORBIDDEN_ERROR)

        scoped = self._session_allowlists.get(runtime_session_id) if runtime_session_id else None
        if scoped is not None and name not in scoped:
            # The agent has the tool; this conversation was not given it. The
            # process was told as much by what it was declared, so a call that
            # arrives anyway is the model acting on a name it read elsewhere.
            logger.info(
                "tool %s: not in the set of conversation %s (agent %s); refused",
                tool.name, runtime_session_id, agent,
            )
            return _refused(OUTCOME_NOT_IN_CONVERSATION, NOT_IN_CONVERSATION_ERROR)
        if facts.parent_engine_call_id and not _callable_by_a_tool(tool):
            # After the allowlists, so a tool the conversation lacks is refused
            # as that — the more basic fact — whoever made the call.
            logger.info("tool %s: called from another tool's call (agent %s), and it is not read-only; refused", tool.name, agent)
            return _refused(OUTCOME_NOT_READ_ONLY, NOT_READ_ONLY_ERROR)
        if facts.parent_engine_call_id and abandoned is not None and abandoned():
            # The model's call has gone (its turn was stopped): what it set
            # going stops at the next call rather than running for nobody.
            return _refused(OUTCOME_ABANDONED, ABANDONED_ERROR)
        conversation = (
            await self._conversation_resolver(agent, runtime_session_id)
            if self._conversation_resolver is not None and runtime_session_id else None
        )
        facts.conversation = conversation
        turn = self._turns.current(runtime_session_id) if self._turns is not None else None
        facts.turn_id = turn.turn_id if turn is not None else ""
        facts.parent_turn_id = parent_turn_of(turn)
        if self._telemetry_content == CONTENT_TEXT and args:
            facts.args = content_text(
                json.dumps(args, ensure_ascii=False, separators=(",", ":")), secrets=turn.secrets if turn is not None else None,
            )
        # The gateway the conversation is in decides what this call may do and
        # with which admin client. May be None: a gateway without channel
        # administration (e.g. Slack) has none; tools that need it raise a
        # ToolError, the rest ignore it.
        gateway = conversation.gateway if conversation else ""
        by_gateway = self._gateway_admins.get(agent, {})
        admin = by_gateway[gateway] if gateway in by_gateway else self._admins.get(agent)
        caps = self._gateway_caps.get(agent, {}).get(gateway)
        # A tool that must be confirmed needs the gateway to carry a card too —
        # the same rule the allowlist is built by (``wiring._gate_tools``).
        needs = tool.requires | (frozenset({CAP_CONFIRMATION}) if tool.requires_confirmation else frozenset())
        if caps is not None and needs - caps:
            logger.info(
                "tool %s: conversation %s is on gateway %s, which lacks %s; refused",
                tool.name, runtime_session_id, gateway or "-", ", ".join(sorted(needs - caps)),
            )
            return _refused(OUTCOME_NOT_THROUGH_GATEWAY, NOT_THROUGH_GATEWAY_ERROR)

        ctx = ToolContext(
            agent_name=agent,
            directory=(
                EntitledDirectory(self._directory, turn.agents, own=agent)
                if turn is not None and turn.agents is not None else self._directory
            ),
            chat_admin=admin,
            settings=self._tool_configs.get(tool.name),
            runtime_session_id=runtime_session_id,
            interaction_svc=self._interaction_svc,
            file_svc=self._file_svc,
            confinement_mechanism=self._confinement_mechanism,
            reader_svc=self._reader_svc,
            task_svc=self._task_svc,
            delegation_svc=self._delegation_svc,
            channel_id=conversation.channel_id if conversation else "",
            conversation_id=conversation.conversation_id if conversation else "",
            user_id=conversation.user_id if conversation else "",
            files_dir=conversation.files_dir if conversation else None,
            received_files=(
                self._received_files_for(conversation.files_dir)
                if self._received_files_for is not None and conversation is not None and conversation.files_dir is not None
                else None
            ),
            conversation_kind=conversation.kind if conversation else "",
            direct=conversation.direct if conversation else False,
            connections=(
                self._connections(agent, conversation.user_id, conversation.gateway, turn)
                if self._connections is not None and conversation and conversation.user_id else None
            ),
            stash=(
                self._stash_for(conversation.files_dir)
                if self._stash_for is not None and conversation is not None and conversation.files_dir is not None
                else None
            ),
            turn=turn,
        )
        if tool.calls_tools:
            ctx.nested = _Nested(self, agent, runtime_session_id, facts.engine_call_id, abandoned)

        # The application's rules, before anything is asked or run: a card
        # shows the call as they left it.
        call = ToolCall(
            agent, tool.name, dict(args), runtime_session_id, gateway=gateway, turn=turn, conversation=conversation,
            from_program=bool(facts.parent_engine_call_id),
        )
        judged = await self._before(call)
        if isinstance(judged, Refuse):
            return _refused(OUTCOME_CALL_REFUSED, POLICY_REFUSED_ERROR.format(reason=judged.reason))
        call, rewrite_notes = judged
        args = dict(call.args)

        # The confirmation a tool declares, enforced HERE and not in the
        # runtime's process: whatever the process holds can be used by anything
        # beside it that can reach the engine's door, which is the same shell
        # the agent runs commands in.
        if tool.requires_confirmation:
            if self._tool_gate is None:
                # Fail closed. A composition with no way to ask cannot answer
                # "yes" on a human's behalf.
                logger.warning("tool %s needs a confirmation and there is no gate", tool.name)
                return _refused(OUTCOME_UNCONFIRMABLE, UNCONFIRMABLE_ERROR)
            pause = (
                self._clock.human_wait(runtime_session_id)
                if self._clock is not None
                else contextlib.nullcontext()
            )
            async with pause:
                # The preview reads the system (a record, a repository) and is
                # part of asking: it belongs to the paused time too.
                preview = await self._preview_of(tool, ctx, args)
                if isinstance(preview, CannotRun):
                    # The tool's own word that there is nothing to ask about:
                    # no card, no question spent, the reason to the model.
                    logger.info("tool %s: cannot run as asked: %s", tool.name, preview.reason)
                    return _refused(OUTCOME_CANNOT_RUN, CANNOT_RUN_ERROR.format(reason=preview.reason))
                outcome = await self._tool_gate.confirm(
                    agent, tool.name, args, runtime_session_id=runtime_session_id,
                    preview=preview, display_name=tool.display_name, grantable=tool.grantable,
                )
            if isinstance(outcome, NotAsked):
                return _refused(OUTCOME_NOT_ASKED, NOT_ASKED_ERROR.format(reason=outcome.reason))
            if isinstance(outcome, Refuse):
                return _refused(OUTCOME_ANSWERS_REFUSED, ANSWERS_REFUSED_ERROR.format(reason=outcome.reason))
            if isinstance(outcome, AllowedWith):
                # The person's answers on the card, applied by the application:
                # the call runs with these, not with what the model proposed.
                args = dict(outcome.args)
                call = replace(call, args=dict(args))
            elif outcome is not ConfirmOutcome.ALLOWED:
                word, error = _REFUSALS[outcome]
                return _refused(word, error)
            if abandoned is not None and abandoned():
                # Approved, but for nobody: the caller left while the card was
                # up and the cancellation has not reached this handler yet.
                logger.warning("tool %s was approved after its caller hung up; not run", tool.name)
                return _refused(OUTCOME_ABANDONED, ABANDONED_ERROR)

        try:
            # Once started, a tool runs to its end: a half-done write because
            # the caller hung up mid-way is worse than a finished one nobody
            # reads. (The wait for a person, above, is what cancellation is for.)
            running = asyncio.ensure_future(tool.execute(ctx, args))
            running.add_done_callback(_log_if_orphaned)
            result = await asyncio.shield(running)
        except ToolError as exc:
            # The reason the model reads goes in the log too: after a person's
            # yes, a system's refusal (what a tracker did not like) is otherwise
            # the model's alone to retell.
            logger.info("tool %s refused after running (agent %s): %s", tool.name, agent, str(exc)[:500])
            if exc.untrusted:
                # Text other people wrote is marked as such in an error too: a
                # failure that quotes it is read as the tool's own voice otherwise.
                return ToolAnswer(
                    error=json.dumps({"untrusted": True, "note": UNTRUSTED_NOTE, "data": str(exc)}, ensure_ascii=False),
                    outcome=OUTCOME_ERROR, untrusted=True,
                )
            # A narrowed call that then failed: the model is told how it was
            # changed, or it reads an error about a call it never made.
            return _refused(OUTCOME_ERROR, " ".join([str(exc), *rewrite_notes]))
        except Exception:
            logger.exception("tool %s crashed (agent %s)", tool.name, agent)
            return _refused(OUTCOME_CRASHED, INTERNAL_TOOL_ERROR)

        logger.info("tool %s ran for agent %s", tool.name, agent)
        # Beside the result, never merged into it: a tool's own result stays its
        # own shape (open_screen already returns keys of its own), and callers
        # that read `result` are unaffected. The description carries the same
        # sentence, but it is read once at registration — this one arrives at the
        # moment the model is deciding whether to write anything else.
        untrusted = tool.returns_untrusted or isinstance(result, Untrusted)
        if isinstance(result, Untrusted):
            result = result.value
        # The application's rules over what the call returned — seen as the
        # tool returned it, before the engine wraps text other people wrote.
        read = await self._after(call, result)
        if isinstance(read, Refuse):
            return _refused(OUTCOME_RESULT_REFUSED, RESULT_REFUSED_ERROR.format(reason=read.reason))
        result = read
        if untrusted:
            # Wrapped, not merely annotated: the boundary around what strangers
            # wrote has to be visible where the text is, so the model can tell
            # the tool's own fields from the quoted ones.
            result = {"untrusted": True, "note": UNTRUSTED_NOTE, "data": result}
        notes = [SPEAKS_TO_USER_NOTE] if tool.speaks_to_user else []
        return ToolAnswer(
            result=result, note="\n\n".join([*notes, *rewrite_notes]), outcome=OUTCOME_OK, untrusted=untrusted,
        )

    async def _before(self, call: ToolCall) -> tuple[ToolCall, list[str]] | Refuse:
        """The call as the application's rules leave it, with what they tell
        the model of a rewrite — or the first refusal. A rule that raises refuses."""
        notes: list[str] = []
        for policy in self._call_policies:
            try:
                judged = await policy.before(call)
            except Exception:
                logger.exception("tool %s: a call policy failed before the call; refused", call.tool)
                return Refuse("the application's policy could not judge this call")
            if isinstance(judged, Refuse):
                logger.info("tool %s: refused by a call policy before the call: %s", call.tool, judged.reason)
                return judged
            if isinstance(judged, Rewrite):
                if not isinstance(judged.args, Mapping):
                    logger.error("tool %s: a call policy rewrote the call to %r; refused", call.tool, type(judged.args).__name__)
                    return Refuse("the application's policy could not judge this call")
                logger.info("tool %s: its arguments were rewritten by a call policy", call.tool)
                call = replace(call, args=dict(judged.args))
                if judged.note:
                    notes.append(judged.note)
            elif not isinstance(judged, Pass):
                logger.error("tool %s: a call policy answered %r before the call; refused", call.tool, type(judged).__name__)
                return Refuse("the application's policy could not judge this call")
        return call, notes

    async def _after(self, call: ToolCall, result: Any) -> Any:
        """What the call returned as the application's rules let the model
        read it — or the first refusal. A rule that raises refuses."""
        for policy in self._call_policies:
            try:
                judged = await policy.after(call, result)
            except Exception:
                logger.exception("tool %s: a call policy failed on the result; refused", call.tool)
                return Refuse("the application's policy could not judge this result")
            if isinstance(judged, Refuse):
                logger.info("tool %s: its result was refused by a call policy: %s", call.tool, judged.reason)
                return judged
            if isinstance(judged, Replace):
                result = judged.result
            elif not isinstance(judged, Pass):
                logger.error("tool %s: a call policy answered %r on the result; refused", call.tool, type(judged).__name__)
                return Refuse("the application's policy could not judge this result")
        return result

    @staticmethod
    async def _preview_of(
        tool: Tool, ctx: ToolContext, args: dict[str, Any]
    ) -> CallPreview | CannotRun | None:
        """What the tool says the call would do, or None — a preview that
        fails must not stand between the person and the decision; the
        arguments are still an honest description of the call. ``CannotRun``
        is the tool's word that the call is impossible as asked."""
        if not isinstance(tool, Describing):
            return None
        try:
            return await tool.describe(ctx, args)
        except Exception:
            logger.exception("tool %s could not describe its call; showing the arguments", tool.name)
            return None


def _callable_by_a_tool(tool: Tool) -> bool:
    """Whether another tool's call may call this one: it only reads, asks
    nobody to confirm it — a card from a loop is a hundred cards, whatever the
    tool says of itself — and does not call tools itself: a loop of loops is
    no longer one call's work."""
    return tool.read_only and not tool.requires_confirmation and not tool.calls_tools


class _Nested:
    """``NestedCalls`` for one call: the agent, conversation and call it was
    made for, every call made from it through the runner's whole path."""

    def __init__(
        self, runner: ToolRunner, agent: str, runtime_session_id: str, engine_call_id: str,
        abandoned: Callable[[], bool] | None,
    ) -> None:
        self._runner = runner
        self._agent = agent
        self._session = runtime_session_id
        self._engine_call_id = engine_call_id
        self._abandoned = abandoned
        self._declared: tuple[DeclaredTool, ...] | None = None

    @property
    def declared(self) -> Sequence[DeclaredTool]:
        if self._declared is None:
            self._declared = self._runner._nested_declared(self._agent, self._session)
        return self._declared

    async def call(self, name: str, args: Mapping[str, Any]) -> ToolAnswer:
        return await self._runner._call(
            self._agent, self._session, name, args, abandoned=self._abandoned, parent_engine_call_id=self._engine_call_id,
        )

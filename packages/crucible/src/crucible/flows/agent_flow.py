# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AgentFlow: turns a batch of conversation messages into one agent reply.

Depends only on ports (AgentRuntime / SessionStore / ChatClient): swapping the
runtime or the platform never touches this file. Batch-native so the coalescer
can merge messages that arrived during a long turn into a single turn/reply.
"""

import asyncio
import contextlib
import copy
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from crucible.answer_shape import OffSchema, shaped
from crucible.containment import one_line, quoted, speaker
from crucible.content_types import format_size, image_dimensions, sniff_image
from crucible.history_budget import cut_message, fit_newest
from crucible.ports.admission import NotAdmitted, TurnAdmission
from crucible.ports.agent import (
    NOTICE_EMPTY_ANSWER,
    NOTICE_MODEL_NOT_ALLOWED,
    NOTICE_STOPPED,
    NOTICE_TRUNCATED,
    STOPPED_MESSAGE,
    AgentBusy,
    AgentError,
    AgentEvent,
    AgentProfile,
    AgentResult,
    AgentRuntime,
    AgentStalled,
    AgentTimeout,
    AgentUnavailable,
    CallCaptions,
    EventCallback,
    PromptImage,
    RuntimeControl,
    notice_for,
)
from crucible.ports.agent.events import (
    Answered,
    MessageRead,
    ModelCallEnded,
    TextDelta,
    ThoughtDelta,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import NO_DELTAS, Deltas, TokenUsage
from crucible.ports.agent.session_control import (
    MODE_REFUSED_OFF,
    ModeRefused,
    SessionModes,
    reads_as_command,
)
from crucible.ports.answer_judge import (
    DEFAULT_MAX_REWRITES,
    WITHHELD_TEXT,
    AnswerAudience,
    AnswerJudge,
    Judgement,
    Pass,
    Revise,
    Withhold,
)
from crucible.ports.attachments import FileKeeper, ReceivedFiles
from crucible.ports.chat.client import ChatClient, ConversationView, WhisperedNotices
from crucible.ports.chat.context import ContextSource, HistorySource
from crucible.ports.chat.flow import AfterTurn, Joined, TurnOutcome, TurnStop
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.ports.chat.reading import READ_MESSAGE_TOOL
from crucible.ports.chat.types import (
    KIND_CHANNEL,
    KIND_THREAD,
    Attachment,
    ConversationRef,
    IncomingMessage,
    PostSnippet,
)
from crucible.ports.connections import CONNECTION_WANTED_FLAG
from crucible.ports.delegation import parent_turn_of
from crucible.ports.entitlement import (
    ConversationProfile,
    ConversationProfiles,
    Entitlement,
    EntitlementSource,
    ModelNotAllowed,
    shared_entitlement,
)
from crucible.ports.following import FollowedTurn, TurnFollower
from crucible.ports.telemetry import (
    CONTENT_LEVELS,
    CONTENT_NONE,
    CONTENT_TEXT,
    AnswerJudged,
    ModelCalled,
    Telemetry,
    TurnEnded,
    content_text,
)
from crucible.ports.turn import (
    CREDENTIAL_PLATFORM,
    ONE_PERSONS_ATTRIBUTE,
    TurnBinding,
    TurnPlace,
    TurnScope,
)
from crucible.store.base import (
    GatewayAddress,
    SessionRecord,
    SessionStore,
    UsageRecord,
    UsageStore,
    derive_runtime_session_id,
    gateway_addresses,
    with_gateway_address,
)

logger = logging.getLogger(__name__)

LOADING_REACTION = "eyes"
EMPTY_ANSWER_MESSAGE = "I thought about it but produced no answer — please try rephrasing."
SILENT_TOOLS_MESSAGE = "I looked things up but came back without an answer — please ask again."
MODEL_NOT_ALLOWED_MESSAGE = (
    "This conversation was given a model the agent may not run. Nothing was done; "
    "the deployment's configuration has to say which models the agent may use."
)
# The model ran out of room. Two sentences for the two cases, because what the
# person just saw differs: a reply that stops mid-way, or nothing at all.
TRUNCATED_MESSAGE = "That answer hit the model's length limit and stops where it does."
TRUNCATED_EMPTY_MESSAGE = (
    "The model hit its length limit before it had answered, so there is nothing to show "
    "— ask again, perhaps for a shorter answer."
)
# What the history a turn is given may hold in all, in characters: the newest
# messages that fit, the oldest of them cut to fit (crucible.history_budget).
DEFAULT_HISTORY_MAX_CHARS = 24_000
# What of one message the history shows: past it the message is cut, its end
# saying how much is left — and, where the agent can, the call that reads it
# whole.
DEFAULT_HISTORY_MESSAGE_MAX_CHARS = 8000
_READABLE_CUT_MARK = "[… {left} more characters — " + READ_MESSAGE_TOOL + '("{message_id}") reads it whole]'
_CHANNEL_BACKFILL_LIMIT = 20
# The prompt's own structure is a handful of lines beginning with `[`: a block
# of quoted material opens with `[context <tag>: <label>]` and closes with
# `[/context <tag>]`; a message is `[@name · time]: text`. Everything quoted
# inside is other people's text and goes through `quoted()`, which escapes a
# leading `[` — so no message can present as a marker or a speaker. The tag is
# drawn once per turn: a closer somebody typed does not carry it. What the model
# is told about this structure is ports/agent/envelope.py.
_LABEL_FIRST_TURN = "earlier conversation"
# Who is asking, from the application: ahead of everything else, since it frames
# both the history and the message.
_LABEL_PREAMBLE = "who is asking"
# The message a command points at (an emoji was put on it): somebody else's
# words, quoted under their name — never after the speaker's own `]: `, where
# the model would take them for the speaker's request.
_LABEL_POINTED_AT = "the message this points at, by {author}"
# What a turn the engine started on an event is about: the report, as data
# from the system it came from — not a person's words and not a request.
_LABEL_EVENT = "event reported by {source}"
# Later turns: what people said in this conversation while the agent wasn't
# addressed (in a channel it only runs when mentioned, so those messages never
# reached it as a turn).
_LABEL_CATCH_UP = "posted since your last reply"
# The engine's own account of the turn before this one when it was cut short:
# which tool calls finished and which never answered, so the model does not
# repeat a call whose effect it never saw.
_LABEL_CUT_SHORT = "the previous turn, which was cut short"
# Attached files are named in the prompt, always: even when a picture also
# travels to the runtime as an image, the agent needs the path to work with it.
_ATTACHMENT_MARKER = "[attached]"
# Defaults for showing pictures to the runtime. The size cap is per image and
# deliberately modest — model backends reject large inline images, and an
# oversized one is still reachable by path.
DEFAULT_INLINE_IMAGE_MAX_BYTES = 4 * 1024 * 1024
# What a picture shown to the runtime may unpack to: a few kilobytes of PNG can
# be a 60000 × 60000 canvas, which the runtime decodes whole.
DEFAULT_INLINE_IMAGE_MAX_PIXELS = 40_000_000
DEFAULT_MAX_INLINE_IMAGES = 4
# How a model backend's complaint about a picture reads, roughly: enough to tell
# a poisoned conversation apart from an ordinary failed turn.
_IMAGE_ERROR_WORDS = ("image", "picture")


def _new_envelope_tag() -> str:
    return secrets.token_hex(3)


def _context_open(tag: str, label: str) -> str:
    return f"[context {tag}: {label}]"


def _context_close(tag: str) -> str:
    return f"[/context {tag}]"


def _format_time(dt: datetime) -> str:
    """Render a message time for the prompt envelope. UTC keeps it unambiguous; the
    newest message is ~now, so the agent can reason about when things were said."""
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _changed(result: AgentResult, **changes: Any) -> AgentResult:
    """A copy of a runtime's result with these fields changed — whatever the
    runtime's own type, the original left as it came."""
    changed = copy.copy(result)
    for name, value in changes.items():
        setattr(changed, name, value)
    return changed


def _joined_runs(first: AgentResult, then: AgentResult) -> AgentResult:
    """A turn that ran twice in its session (a rewrite): the second run's
    answer, with what both spent and every call both made."""
    usage = then.usage if first.usage is None else first.usage if then.usage is None else first.usage + then.usage
    return _changed(then, usage=usage, tool_calls=[*first.tool_calls, *then.tool_calls])


class _TurnFacts:
    """What a turn leaves for its telemetry — the runtime's result when there
    was one, the notice code the person got when there was one — and, while it
    runs, what ``stop`` needs: the runtime session to interrupt, and whether it
    was asked to."""

    def __init__(self, runtime_session_id: str = "", *, scope: TurnScope | None = None, user_id: str = "") -> None:
        self.result: AgentResult | None = None
        self.notice: str = ""
        self.runtime_session_id = runtime_session_id
        self.stopped = False
        # Whose message the turn answers: the only person whose message may
        # join it — the turn was admitted and entitled for them.
        self.user_id = user_id
        # The turn's scope: the message's own where it carried one (an http
        # caller's, a task's), else one of the flow's — every turn has an id.
        self.scope = scope if scope is not None else TurnScope(turn_id=secrets.token_hex(8))
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # The model the turn was built to run on ("" when not spelled) and what
        # it is called with: the record of each model call says whose spend it is.
        self.model = ""
        self.credential = CREDENTIAL_PLATFORM
        # Messages put to the turn while it runs, by the text they were put as,
        # in order: each resolved when the model reads it or the turn ends.
        self.joined: list[tuple[str, Joined]] = []
        # The answers the turn posted before it ended (``Answered``), as the
        # posts in flight; once one is through, the turn's silence after it is
        # not an empty turn (``answered``).
        self.posts: list[asyncio.Task[None]] = []
        self.answered = False


STOPPED_NOTE = (
    "The turn before this one was stopped by the person before it finished. "
    "What it did up to then stands; what it was about to do did not happen."
)


async def _end_followed(followed: "FollowedTurn", outcome: TurnOutcome) -> None:
    """Tell the client following the turn how it ended — never at the turn's expense."""
    try:
        await followed.end(outcome)
    except Exception:  # noqa: BLE001 - a follower's trouble must not cost the turn
        logger.warning("the client following a turn could not be told it ended", exc_info=True)


async def _set_busy(view: ConversationView, ref: ConversationRef, busy: bool) -> None:
    """The platform's view of the conversation, told and never waited on to
    succeed: an indicator that fails to light must not cost the turn, nor may
    its failure stand in for the turn's own."""
    try:
        await view.set_busy(ref, busy)
    except Exception:  # noqa: BLE001 - a view is told, never relied on
        logger.warning("the conversation's view could not be marked %s", "busy" if busy else "free", exc_info=True)


def _named(args: Mapping[str, Any], names: Mapping[str, str]) -> Mapping[str, Any]:
    """The arguments with every path that is a person's file replaced by the
    name they gave it — for the caption alone; the call runs on the paths."""
    if not names:
        return args
    return {
        key: names.get(value, value) if isinstance(value, str)
        else [names.get(v, v) if isinstance(v, str) else v for v in value] if isinstance(value, list)
        else value
        for key, value in args.items()
    }


async def _adopt_all(keeper: FileKeeper, agent: str, key: str, msg: IncomingMessage) -> IncomingMessage:
    if not msg.attachments:
        return msg
    adopted = tuple([await keeper.adopt(agent, key, a) for a in msg.attachments])
    return replace(msg, attachments=adopted)


def _attachment_line(attachment: Attachment, held_back: str = "") -> str:
    """One attached file, as the agent sees it: name, type, size, and the path it
    can read — and why a picture was not shown, when it was held back."""
    # The name is the sender's and the type is the platform's claim: neither
    # may add a line to the prompt.
    kind = one_line(attachment.mime, limit=80) or "unknown type"
    line = (
        f"{_ATTACHMENT_MARKER} {one_line(attachment.name, limit=120)} — {kind}, "
        f"{format_size(attachment.size)} — {attachment.path}"
    )
    return f"{line} — {held_back}" if held_back else line


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class _TurnLog:
    """What one turn's tool calls came to, from the runtime's events: enough to
    tell the next turn what happened when this one was cut short. Captions and
    names only — never arguments, never results."""

    def __init__(self) -> None:
        self._calls: list[tuple[str, str, str]] = []  # (tool, caption, state)
        self._open: dict[str, int] = {}

    def record(self, event: AgentEvent) -> None:
        if isinstance(event, ToolStarted):
            self._open[event.call_id] = len(self._calls)
            self._calls.append((event.tool, event.caption, "running"))
        elif isinstance(event, ToolFinished):
            index = self._open.pop(event.call_id, None)
            if index is not None:
                tool, caption, _ = self._calls[index]
                self._calls[index] = (tool, caption, "failed" if event.is_error else "ok")

    def cut_short_note(self, error: Exception) -> str:
        """One paragraph for the model, in the envelope's quoted block."""
        why = (
            "the model stopped responding" if isinstance(error, AgentStalled)
            else "it ran past its time limit"
        )
        lines = [f"The turn before this one was stopped by the engine: {why}."]
        done = [self._name(c) for c in self._calls if c[2] != "running"]
        running = [self._name(c) for c in self._calls if c[2] == "running"]
        if not self._calls:
            lines.append("It had called no tool.")
        if done:
            lines.append(f"Tool calls that finished, whose results you saw: {', '.join(done)}.")
        if running:
            lines.append(
                f"Still running when it was stopped, so you never saw a result: {', '.join(running)}. "
                "Such a call may have taken effect anyway — check before doing it again."
            )
        return " ".join(lines)

    @staticmethod
    def _name(call: tuple[str, str, str]) -> str:
        tool, caption, state = call
        name = f"{tool} ({caption})" if caption else tool
        return f"{name}, failed" if state == "failed" else name


class ActiveTrace(Protocol):
    """One turn's tool activity, as far as the flow is concerned: it is fed the
    runtime's events and told when the turn is over. What it draws, and where,
    is its own business."""

    def on_event(self, event: AgentEvent) -> None: ...

    async def end(self, *, interrupted: bool = False) -> None: ...


class TurnTracer(Protocol):
    """Hands the flow a trace for each turn. Optional: a flow without one runs
    exactly as before. Declared here rather than imported so this module keeps
    its one rule — it depends on ports and the store, not on the machinery that
    posts widgets."""

    def begin(
        self, record: SessionRecord, chat: ChatClient, *,
        anchor: ConversationRef | None = None, gateway: str = "",
    ) -> ActiveTrace:
        """``anchor`` is the message the turn answers — None when there is no
        real one (a click, a command, a scheduled run); ``gateway`` is the one
        the turn came through, for a tracer that picks a view by it."""
        ...


class AgentFlow:
    def __init__(
        self,
        runtime: AgentRuntime,
        profile: AgentProfile,
        sessions: SessionStore,
        *,
        agent_name: str,
        inline_image_max_bytes: int = DEFAULT_INLINE_IMAGE_MAX_BYTES,
        inline_image_max_pixels: int = DEFAULT_INLINE_IMAGE_MAX_PIXELS,
        max_inline_images: int = DEFAULT_MAX_INLINE_IMAGES,
        history_max_chars: int = DEFAULT_HISTORY_MAX_CHARS,
        history_message_max_chars: int = DEFAULT_HISTORY_MESSAGE_MAX_CHARS,
        can_read_messages: Callable[[str], bool] | None = None,
        tracer: TurnTracer | None = None,
        followers: Mapping[str, TurnFollower] | None = None,
        turns: TurnBinding | None = None,
        flag_notices: Mapping[str, str] | None = None,
        after_turn: Callable[[AfterTurn], Awaitable[None]] | None = None,
        control: RuntimeControl | None = None,
        history: HistorySource | None = None,
        context: ContextSource | None = None,
        entitlements: EntitlementSource | None = None,
        conversation_profiles: ConversationProfiles | None = None,
        admission: TurnAdmission | None = None,
        captions: CallCaptions | None = None,
        keying: ConversationKey | None = None,
        posting_tools: Collection[str] = (),
        file_keeper: FileKeeper | None = None,
        received_files_of: Callable[[str, str], ReceivedFiles] | None = None,
        telemetry: Telemetry | None = None,
        telemetry_content: str = CONTENT_NONE,
        ledger: UsageStore | None = None,
        envelope_tag: Callable[[], str] = _new_envelope_tag,
        answer_judge: AnswerJudge | None = None,
        max_rewrites: int = DEFAULT_MAX_REWRITES,
    ) -> None:
        if max_rewrites < 0:
            raise ValueError(f"max_rewrites must be 0 or more, not {max_rewrites}")
        if telemetry_content not in CONTENT_LEVELS:
            raise ValueError(f"telemetry_content must be one of {', '.join(CONTENT_LEVELS)}, not {telemetry_content!r}")
        if history_max_chars <= 0 or history_message_max_chars <= 0:
            raise ValueError(
                "history_max_chars and history_message_max_chars must be positive, "
                f"not {history_max_chars} and {history_message_max_chars}"
            )
        if (entitlements is None) != (conversation_profiles is None):
            raise ValueError(
                "AgentFlow needs entitlements and conversation_profiles together: one "
                "says what a conversation may do, the other builds the profile that does it"
            )
        self._runtime = runtime
        self._profile = profile
        self._sessions = sessions
        self._agent_name = agent_name
        self._tracer = tracer
        # Who follows a turn as it runs, by the gateway it came through — by
        # the gateway's name, as the tracer is picked, never by the type of
        # the chat client. A gateway with none is followed by nobody.
        self._followers = dict(followers or {})
        self._telemetry_content = telemetry_content
        # The tools whose call puts something in front of a person (a widget, a
        # form, a panel, a file, a message — ``speaks_to_user`` or
        # ``posts_to_user``): a turn that called one and wrote nothing has
        # reached them. Any other tool-only turn has not.
        self._posting_tools = frozenset(posting_tools)
        # Where the conversation's files are kept: a file a gateway saved under
        # the key it could compute is taken into the conversation as keyed here.
        self._file_keeper = file_keeper
        # (agent, conversation key) -> what the conversation received, for the
        # captions: a call on a person's file is captioned with the name they
        # gave it, not the name on disk. None = captions see the paths.
        self._received_files_of = received_files_of
        # Where a turn's telemetry goes (None = nobody listens).
        self._telemetry = telemetry
        # What the application says of an answer before it is posted, and how
        # many times the model may write it again (``ports.answer_judge``).
        # While one is set, nothing of an answer's text goes out before its
        # judgement — the text as it is written included.
        self._answer_judge = answer_judge
        self._max_rewrites = max_rewrites
        # Where a message's TurnScope is bound for the length of its turn, so the
        # tools the turn calls can read it. None = messages here carry none.
        self._turns = turns
        # What to say for a flag a tool left on the turn's scope ("the session
        # has expired"): flag -> sentence. A flag with no sentence is still
        # reported, as itself — the code is what a program acts on.
        self._flag_notices = dict(flag_notices or {})
        # The application's word after a turn: told of every turn that ran,
        # with the flags its tools left, once the answer and the notices are out.
        self._after_turn = after_turn
        # Asked, on a conversation the store already knows, whether the runtime
        # still remembers it, and told to interrupt a turn a person stops. None
        # = trust the store, and nothing here can be stopped.
        self._control = control
        # The turns in flight, by conversation key and by every address the
        # anchor carried (gateway, a platform id — the conversation's, the
        # thread's, the channel's): what ``stop`` finds, whichever name the
        # caller knows.
        self._active: dict[str, _TurnFacts] = {}
        self._active_at: dict[tuple[str, str], _TurnFacts] = {}
        # Where the conversation is kept when the platform cannot hand it back
        # (a direct message over http has no thread to read). Consulted only on
        # a turn the runtime starts from nothing, and only when the platform
        # had nothing to replay.
        self._history = history
        # Who is asking, from the application, ahead of the message. Every turn.
        self._context = context
        # What this conversation may do, from the application, every turn — and
        # what turns the answer into the profile the turn runs with. None =
        # every conversation runs with the agent's profile.
        self._entitlements = entitlements
        # Whether a turn may run at all (ports.admission); None = every turn may.
        self._admission = admission
        # The ledger of what turns cost, for the budgets (None = nobody keeps it).
        self._ledger = ledger
        self._conversation_profiles = conversation_profiles
        # Who captions a tool call for the person watching ("Reading X-1"):
        # asked once per call here, so every trace reads the same line.
        self._captions = captions
        # Which conversation a message belongs to — the key its session is kept
        # under. The platform's own id unless the application keys conversations
        # across gateways.
        self._keying: ConversationKey = keying or PlatformKey()
        # The code on this turn's context markers. Injectable so a test can pin
        # it; the default is fresh per prompt.
        self._envelope_tag = envelope_tag
        self._own_user_ids: set[str] = set()
        self._inline_image_max_bytes = inline_image_max_bytes
        self._inline_image_max_pixels = inline_image_max_pixels
        self._max_inline_images = max_inline_images
        self._history_max_chars = history_max_chars
        self._history_message_max_chars = history_message_max_chars
        # Whether a conversation's turn has the tool that reads a message
        # whole, by its runtime session — asked once the turn's profile is
        # built, so what its gateway, its channel and the application leave it
        # is what counts. A cut message names the call only then. None = never.
        self._can_read_messages = can_read_messages

    def add_identity(self, user_id: str) -> None:
        """This agent's own user id on one gateway, learned at that gateway's
        login — one per gateway the agent is reached through. Used to keep the
        agent's own posts out of replayed history (they are already in its
        runtime session). None added = no filtering."""
        if user_id:
            self._own_user_ids.add(user_id)

    @property
    def profile(self) -> AgentProfile:
        """The profile the next turn will use — kept current by set_profile, so
        a caller that runs something outside the flow (a memoryless scheduled
        run) uses the same configuration a reload just applied."""
        return self._profile

    def set_profile(self, profile: AgentProfile) -> None:
        """Swap the profile the next turn runs with (hot-reload). A live
        conversation picks it up on its next turn too: the runtime restarts a
        process whose profile is not the one it was started with, and resumes
        the conversation's memory."""
        self._profile = profile

    async def _turn_entitlement(self, msgs: list[IncomingMessage]) -> Entitlement | None:
        """What this turn's conversation is entitled to, when the application
        says: a batch may hold several people's messages (a channel, a thread):
        each is asked about once, and the turn gets what they are jointly
        entitled to — the tools and the agents all of them may use,
        instructions only where they agree. None without a source."""
        if self._entitlements is None:
            return None
        first_by_author = {m.user_id: m for m in reversed(msgs)}
        answers = [
            await self._entitlements.entitlement(self._agent_name, m)
            for m in first_by_author.values()
        ]
        return answers[0] if len(answers) == 1 else shared_entitlement(answers)

    def _turn_profile(self, entitlement: Entitlement | None, record: SessionRecord, gateway: str) -> ConversationProfile:
        """The profile this turn runs with: the agent's, or the conversation's
        own when the application entitles it to less or tells it more, or its
        ``gateway`` cannot carry out all the agent's tools — and which model it
        runs on, called with what. Raises ``ModelNotAllowed``."""
        if self._conversation_profiles is None:
            return ConversationProfile(self._profile)
        return self._conversation_profiles.build(
            self._agent_name, self._profile, entitlement or Entitlement(), record.runtime_session_id, gateway=gateway,
        )

    async def handle(self, msg: IncomingMessage, chat: ChatClient) -> TurnOutcome:
        return await self.handle_batch([msg], chat)

    async def handle_batch(
        self, msgs: list[IncomingMessage], chat: ChatClient
    ) -> TurnOutcome:
        """Handle one or more messages of the SAME conversation as a single turn.

        Dedup drops replays; the newest surviving message anchors the reply (its
        thread position, hop accounting). All messages share the runtime session,
        so their texts are merged into one prompt with per-message attribution.

        The outcome is for a caller that started this turn and has to report on
        it; a gateway ignores it. Every failing outcome has already been told to
        the user by the time it is returned."""
        fresh = [
            m
            for m in msgs
            if await self._sessions.mark_processed(self._agent_name, m.ref.message_id)
        ]
        if not fresh:
            return TurnOutcome.DUPLICATE
        key = self._keying.key(self._agent_name, fresh[-1])
        if self._file_keeper is not None:
            # The gateway saved what people attached under the key it could
            # compute; the conversation's key is settled here, so the files
            # follow it — a tool's directory and the prompt's path then agree.
            fresh = [await _adopt_all(self._file_keeper, self._agent_name, key, m) for m in fresh]
        anchor = fresh[-1]

        record, created = await self._sessions.get_or_create(
            self._agent_name, anchor.channel_id, key, anchor.kind,
            user_id=anchor.user_id, gateway=anchor.gateway,
        )
        if anchor.gateway:
            # How this conversation is addressed on the gateway the message came
            # through: the platform's ids, kept so a card or an engine-started
            # turn can reach it there — written once per gateway, and again
            # when the address moved.
            prior = gateway_addresses(record).get(anchor.gateway)
            # Who reads the place: what the gateway said of the person's message.
            # A message the engine made (a click, a command, a form, a turn it
            # started) says nothing about it and leaves the flag as it stands.
            direct = (
                prior.direct if anchor.synthetic and prior is not None
                else anchor.direct
            )
            address = GatewayAddress(anchor.channel_id, anchor.conversation_id, anchor.kind, direct=direct)
            if prior != address:
                await self._sessions.set_gateway_address(self._agent_name, key, anchor.gateway, address)
                record = replace(record, gateways=with_gateway_address(record, anchor.gateway, address))
        started = time.monotonic()
        facts = _TurnFacts(record.runtime_session_id, scope=anchor.turn, user_id=anchor.user_id)
        if anchor.cwd:
            # The turn's folder is the tools' to read too: a file the turn
            # wrote there may be sent from it (``ChatFileService``).
            facts.scope = replace(facts.scope, cwd=anchor.cwd)
        if self._keying.one_persons(self._agent_name, anchor) and ONE_PERSONS_ATTRIBUTE not in facts.scope.attributes:
            # The conversation is one person's own — a direct message, one kept
            # per author — which the tools that act as the person go by.
            facts.scope = replace(facts.scope, attributes={**facts.scope.attributes, ONE_PERSONS_ATTRIBUTE: "1"})
        # A client that follows the conversation's turns is told of this one
        # from here — a turn not admitted included — to its end.
        follower = self._followers.get(anchor.gateway)
        followed = follower.follow(anchor, facts.scope.turn_id) if follower is not None else None
        outcome = TurnOutcome.ERROR
        try:
            outcome = await self._admitted_turn(fresh, anchor, key, record, created, chat, facts, started, followed)
        finally:
            if followed is not None:
                await _end_followed(followed, outcome)
        return outcome

    async def _admitted_turn(
        self, fresh: list[IncomingMessage], anchor: IncomingMessage, key: str, record: SessionRecord,
        created: bool, chat: ChatClient, facts: _TurnFacts, started: float, followed: FollowedTurn | None,
    ) -> TurnOutcome:
        refused = await self._first_not_admitted(fresh, chat) if self._admission is not None else None
        if refused is not None:
            # Nothing ran: no prompt, no process, no reaction. Each person not
            # admitted has been told, alone; a caller that started the turn
            # learns it did not happen.
            facts.notice = refused.code
            if self._telemetry is not None:
                self._tell_turn(fresh, anchor, key, TurnOutcome.NOT_ADMITTED, facts, time.monotonic() - started)
            return TurnOutcome.NOT_ADMITTED
        # Every name the gateway may know the conversation by — the id, the
        # thread, the message itself (Slack opens a session under it), and in a
        # direct message its channel, which is the conversation there — so a
        # stop that names any of them finds the turn, even where the
        # application keyed the message elsewhere. A channel's name is not a
        # thread's: a /stop in a channel does not reach a thread of it.
        names = [anchor.conversation_id, anchor.ref.thread_root_id, anchor.ref.message_id]
        if anchor.direct:
            names.append(anchor.channel_id)
        addresses = {(anchor.gateway, name) for name in names if name}
        self._active[key] = facts
        for address in addresses:
            self._active_at.setdefault(address, facts)
        try:
            outcome = await self._turn(fresh, anchor, record, created, chat, facts, followed)
        finally:
            self._settle_joined(facts)
            self._active.pop(key, None)
            for address in addresses:
                if self._active_at.get(address) is facts:
                    del self._active_at[address]
        if self._telemetry is not None:
            self._tell_turn(fresh, anchor, key, outcome, facts, time.monotonic() - started)
        if self._ledger is not None and facts.result is not None and facts.result.usage is not None:
            await self._keep_usage(anchor, facts.result.usage)
        if facts.scope.flags:
            # After the answer or the failure notice: a tool's note about the turn
            # ("your session expired") reads as the footnote it is. Read from the
            # scope the turn ran under — the one the registry published. A
            # missing account is the application's to act on, not a sentence.
            for flag in sorted(facts.scope.flags):
                if flag.startswith(CONNECTION_WANTED_FLAG):
                    continue
                await chat.post_notice(
                    anchor.ref, self._flag_notices.get(flag, flag), code=flag
                )
        if self._after_turn is not None:
            try:
                await self._after_turn(AfterTurn(
                    agent=self._agent_name, gateway=anchor.gateway, ref=anchor.ref,
                    conversation_id=anchor.conversation_id, user_id=facts.user_id, outcome=outcome,
                    flags=frozenset(facts.scope.flags), turn_id=facts.scope.turn_id,
                ))
            except Exception:  # noqa: BLE001 - the application's hook must not cost the turn
                logger.exception("the after_turn hook raised for %s/%s", self._agent_name, key)
        return outcome

    async def _first_not_admitted(self, msgs: list[IncomingMessage], chat: ChatClient) -> NotAdmitted | None:
        """Whether the turn may run: every author of its messages is admitted.
        Each is asked about once, with their newest message — where they will
        look for the answer; each who is not is told, alone — in the open
        without the link where the client cannot speak to one person. The
        first refusal is the turn's word for how it ended; None = admitted."""
        assert self._admission is not None
        newest_by_author = {m.user_id: m for m in msgs}
        first: NotAdmitted | None = None
        for msg in newest_by_author.values():
            verdict = await self._admission.admit(self._agent_name, msg)
            if verdict is None:
                continue
            first = first or verdict
            await self._tell_not_admitted(chat, msg, verdict)
        return first

    async def _keep_usage(self, anchor: IncomingMessage, usage: TokenUsage) -> None:
        """What the turn cost, written to the ledger as the person's and the
        agent's — never at the turn's expense."""
        try:
            await self._ledger.add_usage(UsageRecord(  # type: ignore[union-attr]
                agent=self._agent_name, user_id=anchor.user_id,
                at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                input=usage.input, output=usage.output, cache_read=usage.cache_read, cache_write=usage.cache_write,
                total=usage.total, cost_usd=usage.cost_usd,
            ))
        except Exception:  # noqa: BLE001 - the ledger must never cost the turn
            logger.warning("the turn's cost could not be written to the ledger", exc_info=True)

    async def _tell_not_admitted(self, chat: ChatClient, msg: IncomingMessage, verdict: NotAdmitted) -> None:
        # A message with no author (an engine-started turn from a dispatcher
        # that named nobody) has nobody to be told alone.
        if msg.user_id and isinstance(chat, WhisperedNotices):
            try:
                await chat.whisper_notice(
                    msg.ref, msg.user_id, verdict.text, code=verdict.code, link=verdict.link, label=verdict.label,
                )
                return
            except Exception:  # noqa: BLE001 - a bot without the platform's permission for it, say
                logger.warning(
                    "the %s client could not speak to %s alone; the word goes out without the link",
                    msg.gateway or "chat", msg.user_id, exc_info=True,
                )
        elif verdict.link:
            logger.warning(
                "the %s client cannot speak to %s alone in a conversation; the link was not delivered",
                msg.gateway or "chat", msg.user_id or "a message with no author",
            )
        # The link is the person's alone and the conversation is not: the word
        # goes out without it.
        await chat.post_notice(msg.ref, verdict.text, code=verdict.code)

    async def join(self, msg: IncomingMessage, chat: ChatClient) -> Joined | None:
        """Put ``msg`` to the turn running in its conversation (``TurnJoiner``):
        rendered as the speaker line a prompt would carry, handed to the
        runtime to be read before the model's next call. None when no turn
        runs there, the message carries files (a turn in flight takes none),
        the message is not the turn's own person's — the turn was admitted and
        entitled for them alone, so another's words wait for a turn of their
        own — or the runtime cannot take it: the caller makes a turn of it."""
        if msg.attachments or self._control is None:
            return None
        if reads_as_command(msg.text) and self._control.passes_commands(self._profile):
            # The runtime's own command is a turn of its own, never words
            # put to the turn running.
            return None
        key = self._keying.key(self._agent_name, msg)
        facts = self._active.get(key)
        if facts is None or not facts.runtime_session_id or msg.user_id != facts.user_id:
            return None
        rendered = self._render_joined(msg)
        if not await self._control.join_turn(facts.runtime_session_id, rendered):
            return None
        joined = Joined(message=msg, read=asyncio.get_running_loop().create_future())
        facts.joined.append((rendered, joined))
        logger.info("a message joined the running turn in %s/%s", self._agent_name, key)
        return joined

    def _audience(self, anchor: IncomingMessage) -> AnswerAudience:
        return AnswerAudience(
            agent=self._agent_name, gateway=anchor.gateway, ref=anchor.ref, kind=anchor.kind, direct=anchor.direct,
            user_id=anchor.user_id,
        )

    async def _judgement(self, anchor: IncomingMessage, text: str, rewrite: int) -> Judgement:
        """The application's judgement on one writing of an answer. One it
        could not give (an exception, an answer that is no judgement) holds
        the answer back."""
        assert self._answer_judge is not None
        try:
            judgement = await self._answer_judge.judge(self._audience(anchor), text, rewrite)
        except Exception:  # noqa: BLE001 - an answer nobody could judge does not go
            logger.exception("agent %s: the answer judge failed; the answer is held back", self._agent_name)
            return Withhold(WITHHELD_TEXT)
        if not isinstance(judgement, (Pass, Revise, Withhold)):
            logger.error("agent %s: the answer judge gave %r, not a judgement; the answer is held back",
                         self._agent_name, type(judgement).__name__)
            return Withhold(WITHHELD_TEXT)
        return judgement

    def _tell_judged(self, outcome: str, rewrite: int, facts: _TurnFacts) -> None:
        logger.info("agent %s: its answer (rewrite %d) was %s", self._agent_name, rewrite, outcome)
        if self._telemetry is not None:
            self._telemetry.record(AnswerJudged(
                agent=self._agent_name, outcome=outcome, rewrite=rewrite, turn_id=facts.scope.turn_id,
            ))

    async def _judged(
        self, profile: AgentProfile, runtime_session_id: str, anchor: IncomingMessage, result: AgentResult,
        facts: _TurnFacts, observer: EventCallback, deltas: Deltas,
    ) -> tuple[AgentResult, Withhold | None]:
        """The turn's answer as the application lets it go: as it is, written
        again in the same session for the reason it gives (up to
        ``max_rewrites`` times), or held back — its ``Withhold``, or
        ``WITHHELD_TEXT`` once the rewrites ran out or a rewrite said nothing.
        The usage and the calls of every run add up to the turn's."""
        rewrite = 0
        while True:
            judgement = await self._judgement(anchor, result.text, rewrite)
            if isinstance(judgement, Pass):
                self._tell_judged("passed", rewrite, facts)
                return result, None
            if isinstance(judgement, Withhold):
                self._tell_judged("withheld", rewrite, facts)
                return result, judgement
            if rewrite == self._max_rewrites:
                self._tell_judged("withheld", rewrite, facts)  # out of rewrites
                return result, Withhold(WITHHELD_TEXT)
            self._tell_judged("revised", rewrite, facts)
            again = await self._runtime.run_stateful(
                profile, runtime_session_id, self._revise_prompt(judgement.reason),
                on_event=observer, cwd=anchor.cwd or None, deltas=deltas,
            )
            result = _joined_runs(result, again)
            rewrite += 1
            if not again.text or facts.stopped:
                self._tell_judged("withheld", rewrite, facts)  # nothing to judge
                return result, Withhold(WITHHELD_TEXT)

    async def _stopped_text(
        self, anchor: IncomingMessage, text: str, withheld: Withhold | None, facts: _TurnFacts,
    ) -> str:
        """What a stopped turn posts of what the model had written: as it is
        without a judge; with one, only what the judge lets go — a stop must
        not be a way past it."""
        if self._answer_judge is None or not text:
            return text
        if withheld is not None:
            return withheld.text
        judgement = await self._judgement(anchor, text, 0)
        if isinstance(judgement, Pass):
            self._tell_judged("passed", 0, facts)
            return text
        self._tell_judged("withheld", 0, facts)
        return judgement.text if isinstance(judgement, Withhold) else WITHHELD_TEXT

    async def _post_answered(
        self, chat: ChatClient, anchor: IncomingMessage, text: str, hop: int, facts: _TurnFacts,
    ) -> None:
        """An answer the model gave mid-turn (``Answered``), past the
        application's judge: the session is busy with the rest of the turn,
        so an answer it would have written again is held back instead."""
        if self._answer_judge is None:
            await chat.post_reply(anchor.ref, text, hop_depth=hop)
            return
        judgement = await self._judgement(anchor, text, 0)
        if isinstance(judgement, Pass):
            self._tell_judged("passed", 0, facts)
            await chat.post_reply(anchor.ref, text, hop_depth=hop)
            return
        self._tell_judged("withheld", 0, facts)
        await self._post_withheld(chat, anchor, judgement if isinstance(judgement, Withhold) else Withhold(WITHHELD_TEXT), hop)

    async def _post_withheld(self, chat: ChatClient, anchor: IncomingMessage, withheld: Withhold, hop: int) -> None:
        """What goes where an answer was held back, and the answer the
        application had for the person alone, where the gateway can reach one."""
        await chat.post_reply(anchor.ref, withheld.text, hop_depth=hop)
        if withheld.private and anchor.user_id and isinstance(chat, WhisperedNotices):
            await chat.whisper_notice(anchor.ref, anchor.user_id, withheld.private)
        elif withheld.private:
            logger.info("agent %s: the answer for the person alone was not sent: this gateway reaches nobody alone", self._agent_name)

    def _revise_prompt(self, reason: str) -> str:
        """The note that has the model write its answer again: the
        application's words, never a person's."""
        return (
            "Your last answer was not posted — the application that runs you held it back: "
            f"{one_line(reason, limit=500)}. Write the answer again for this conversation, keeping that in mind. "
            "Do not mention this note."
        )

    def _reshape_prompt(self, schema: Mapping[str, Any], missed: str) -> str:
        """The one more prompt when the answer missed its schema: the schema as
        data, what did not match, and the ask — JSON alone this time."""
        tag = self._envelope_tag()
        return (
            f"{_context_open(tag, 'the JSON schema the answer must match')}\n"
            f"{quoted(json.dumps(dict(schema), ensure_ascii=False))}\n{_context_close(tag)}\n"
            f"Your answer did not match that schema: {one_line(missed, limit=300)}. "
            "Answer again with the JSON alone — nothing before it, nothing after it."
        )

    def _render_joined(self, msg: IncomingMessage) -> str:
        """One message as the model is to read it mid-turn: its speaker line,
        as in a prompt — the conversation is already in the session — with the
        event it reports, when it reports one (an answer another agent gave),
        quoted as data ahead of the line, as the prompt renders it."""
        author = f"@{speaker(msg.username)}" if msg.username else speaker(msg.user_id)
        if msg.is_from_bot:
            author = f"{author} (agent)"
        when = f" · {_format_time(msg.timestamp)}" if msg.timestamp else ""
        line = f"[{author}{when}]: {quoted(msg.text, inline=True)}"
        if msg.event is None:
            return line
        tag = self._envelope_tag()
        label = msg.event.label or _LABEL_EVENT.format(source=speaker(msg.event.source))
        return f"{_context_open(tag, label)}\n{quoted(msg.event.text)}\n{_context_close(tag)}\n{line}"

    @staticmethod
    async def _await_posts(facts: _TurnFacts) -> None:
        """The answers posted mid-turn, through before the turn's own reply —
        so they stand in order; one that failed is logged, and does not count
        as an answer the person got."""
        if not facts.posts:
            return
        outcomes = await asyncio.gather(*facts.posts, return_exceptions=True)
        facts.posts.clear()
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                logger.warning("an answer posted mid-turn did not go through: %s", outcome)
            else:
                facts.answered = True

    def _mark_read(self, facts: _TurnFacts, text: str) -> None:
        for index, (rendered, joined) in enumerate(facts.joined):
            if rendered == text and not joined.read.done():
                joined.read.set_result(True)
                del facts.joined[index]
                return

    @staticmethod
    def _settle_joined(facts: _TurnFacts) -> None:
        """The turn is over: whatever it never read, it never will."""
        for _rendered, joined in facts.joined:
            if not joined.read.done():
                joined.read.set_result(False)
        facts.joined.clear()

    async def stop(self, conversation_id: str, *, gateway: str = "", user_id: str = "") -> TurnStop:
        """Stop the turn running in this conversation (``StoppableSink``): the
        runtime is told to interrupt it, and the turn ends as stopped — what it
        had posted, a notice, a note for the next turn. The conversation is
        named by its key, or with ``gateway`` by the platform's id the turn's
        message carried. ``NOTHING_RUNNING`` when no turn is running here or
        the runtime cannot be told; ``NOT_THEIRS`` when ``user_id`` is somebody
        other than the person the turn answers — in a channel, a thread, the
        turn is theirs to stop and nobody else's."""
        facts = self._active.get(conversation_id)
        if facts is None and gateway:
            facts = self._active_at.get((gateway, conversation_id))
        if facts is None or self._control is None or not facts.runtime_session_id:
            return TurnStop.NOTHING_RUNNING
        if user_id and facts.user_id and user_id != facts.user_id:
            logger.info("turn in %s/%s: a stop by %s refused, the turn answers %s",
                        self._agent_name, conversation_id, user_id, facts.user_id)
            return TurnStop.NOT_THEIRS
        cancelled = await self._control.cancel(facts.runtime_session_id)
        # Only a turn the runtime did interrupt ends as stopped: one it had not
        # yet begun runs on and ends on its own terms.
        facts.stopped = cancelled
        logger.info("turn in %s/%s stopped by request (%s)", self._agent_name, conversation_id,
                    "interrupted" if cancelled else "nothing was running")
        return TurnStop.STOPPED if cancelled else TurnStop.NOTHING_RUNNING

    async def set_mode(self, conversation_id: str, mode: str) -> SessionModes:
        """Put the conversation's runtime session in ``mode`` (``ModeSetter``),
        the conversation named by its key; the runtime remembers it for the
        conversation. Raises ``ModeRefused`` — the agent's profile hands no
        mode to a client, the runtime offers no such mode, or no session of
        the conversation is live."""
        if self._control is None:
            raise ModeRefused(MODE_REFUSED_OFF, f"agent {self._agent_name}: its runtime cannot be told a mode here")
        modes = await self._control.set_mode(
            self._agent_name, derive_runtime_session_id(self._agent_name, conversation_id), mode,
        )
        logger.info("conversation %s/%s: mode %r set by request", self._agent_name, conversation_id, mode)
        return modes

    def _command_of(self, msgs: list[IncomingMessage], profile: AgentProfile) -> str:
        """The runtime's own command a turn hands it as written, or "": a
        batch of one message — a person's, typed: not made by the engine or
        another agent, carrying no file and no schema for the answer — that
        reads as a command, on a profile whose runtime passes commands. Any
        other message reaches the model with its speaker line, a ``/`` and all
        — and so does a command on the conversation's first turn (the
        caller's to decide)."""
        if len(msgs) != 1 or self._control is None:
            return ""
        msg = msgs[0]
        if (
            msg.synthetic or msg.engine_started or msg.is_from_bot or msg.event is not None or msg.attachments
            or msg.output_schema is not None or not reads_as_command(msg.text)
        ):
            return ""
        return msg.text.strip() if self._control.passes_commands(profile) else ""

    async def _end_stopped(
        self, anchor: IncomingMessage, chat: ChatClient, facts: _TurnFacts, text: str,
    ) -> TurnOutcome:
        """A turn a person stopped: what the model had said is posted, then the
        notice; the next turn is told the previous one did not finish."""
        if text:
            await chat.post_reply(anchor.ref, text)
        await self._sessions.set_cut_short(self._agent_name, anchor.conversation_id, STOPPED_NOTE)
        facts.notice = NOTICE_STOPPED
        await chat.post_notice(anchor.ref, STOPPED_MESSAGE, code=NOTICE_STOPPED)
        return TurnOutcome.STOPPED

    def _tell_turn(
        self, fresh: list[IncomingMessage], anchor: IncomingMessage, key: str,
        outcome: TurnOutcome, facts: _TurnFacts, duration_s: float,
    ) -> None:
        assert self._telemetry is not None
        result = facts.result
        try:
            self._telemetry.record(TurnEnded(
                agent=self._agent_name, gateway=anchor.gateway, user_id=anchor.user_id, conversation_id=key,
                kind=anchor.kind, direct=anchor.direct, synthetic=anchor.synthetic,
                messages=len(fresh), attachments=sum(len(m.attachments) for m in fresh),
                outcome=outcome.name.lower(), notice=facts.notice, duration_s=duration_s,
                model=result.model if result is not None else "",
                stop_reason=(result.stop_reason or "") if result is not None else "",
                tool_calls=tuple(result.tool_calls) if result is not None else (),
                truncated=result.truncated if result is not None else False,
                usage=result.usage if result is not None else None,
                turn_id=facts.scope.turn_id, started_at=facts.started_at, parent_turn_id=parent_turn_of(facts.scope),
                **self._content_fields(fresh, facts),
            ))
        except Exception:  # noqa: BLE001 - telemetry must never cost the turn
            logger.warning("telemetry failed to record a turn", exc_info=True)

    def _content_fields(self, fresh: list[IncomingMessage], facts: _TurnFacts) -> dict[str, str]:
        """What the turn was asked and what it answered, for a receiver told to
        carry text; nothing otherwise."""
        if self._telemetry_content != CONTENT_TEXT:
            return {}
        turn_secrets = facts.scope.secrets
        asked = "\n".join(m.text for m in fresh if m.text)
        replied = facts.result.text if facts.result is not None else ""
        return {
            "input_text": content_text(asked, secrets=turn_secrets) if asked else "",
            "output_text": content_text(replied, secrets=turn_secrets) if replied else "",
        }

    def _tell_answer(self, anchor: IncomingMessage, key: str, facts: _TurnFacts, call: ModelCallEnded) -> None:
        assert self._telemetry is not None
        try:
            # A fallback model that answered instead is called with the
            # platform's key: a person's account pays for their model alone.
            on_turn_model = not facts.model or not call.model or call.model == facts.model
            self._telemetry.record(ModelCalled(
                agent=self._agent_name, turn_id=facts.scope.turn_id, conversation_id=key, user_id=anchor.user_id,
                gateway=anchor.gateway, index=call.index, model=call.model, usage=call.usage,
                stop_reason=call.stop_reason, duration_s=call.duration_s,
                started_at=(datetime.now(timezone.utc) - timedelta(seconds=call.duration_s)).isoformat(timespec="seconds"),
                parent_turn_id=parent_turn_of(facts.scope),
                credential=facts.credential if on_turn_model else CREDENTIAL_PLATFORM,
            ))
        except Exception:  # noqa: BLE001 - telemetry must never cost the turn
            logger.warning("telemetry failed to record a model call", exc_info=True)

    async def _turn(
        self,
        fresh: list[IncomingMessage],
        anchor: IncomingMessage,
        record: SessionRecord,
        created: bool,
        chat: ChatClient,
        facts: _TurnFacts,
        followed: FollowedTurn | None = None,
    ) -> TurnOutcome:
        if created and self._control is not None and await self._control.drop_session(
            self._agent_name, record.runtime_session_id,
        ):
            # A conversation the store has never seen, and yet a process here
            # holds it: it was forgotten elsewhere — by hand, on another
            # replica — while the process lived. The process goes, and what
            # the runtime remembers decides: nothing after a delete, all of it
            # where only the record was lost.
            logger.info(
                "agent %s: conversation %s was forgotten while its process lived; the process is ended",
                self._agent_name, record.conversation_id,
            )
        # A first turn for the runtime is not only a conversation the store has
        # never seen: a session the runtime has forgotten (evicted, wiped with
        # the pod's disk, reset by an operator) also starts from nothing, and
        # replaying the history then is what keeps the conversation one.
        first_turn = created or (
            self._control is not None
            and not await self._control.has_memory(self._agent_name, record.runtime_session_id)
        )
        # On a later turn, last_active is still the PREVIOUS turn's end (touch()
        # runs after the turn, and get_or_create doesn't refresh it) — exactly the
        # cursor for "what was said while we weren't addressed". Unless this
        # process's memory of the conversation is older than that: the
        # conversation went on elsewhere (another process ran turns of it), and
        # the catch-up starts where the memory here ends. Only a memory older
        # than the cursor is stale; otherwise it has every turn, and the
        # catch-up is the platform's alone.
        since = None if first_turn else _parse_iso(record.last_active)
        memory_at = (
            await self._control.memory_updated_at(self._agent_name, record.runtime_session_id)
            if self._control is not None and not first_turn
            else None
        )
        stale = since is not None and memory_at is not None and memory_at < since
        if not stale:
            memory_at = None
        else:
            since = memory_at
        # The turn's profile before its prompt: what the conversation may use
        # this turn — its gateway's, its channel's, the application's narrowing
        # — decides what the prompt may point it at.
        entitlement = await self._turn_entitlement(fresh)
        try:
            built = self._turn_profile(entitlement, record, anchor.gateway)
        except ModelNotAllowed as exc:
            # The application's answer and the agent's profile disagree: the
            # deployment's to settle, and nothing runs meanwhile.
            logger.error("agent turn for %s refused: %s", record.runtime_session_id, exc)
            facts.notice = NOTICE_MODEL_NOT_ALLOWED
            await chat.post_notice(anchor.ref, MODEL_NOT_ALLOWED_MESSAGE, code=NOTICE_MODEL_NOT_ALLOWED)
            return TurnOutcome.ERROR
        profile = built.profile
        # Not on a first turn: the runtime would run the command in a session
        # that never heard the conversation, and the history replay that
        # keeps it one would be skipped. The message reaches the model as
        # words, the replay with it.
        command = "" if first_turn else self._command_of(fresh, profile)
        if command:
            # The runtime's own command, as the person wrote it: no speaker
            # line, no history, no image — the runtime runs it, not the model.
            images: list[PromptImage] = []
            prompt = command
            logger.info("agent turn for %s hands the runtime its own command %r", record.runtime_session_id, command.split()[0])
        else:
            images, held_back = await self._inline_images(fresh)
            prompt = await self._render_prompt(
                fresh, chat, first_turn=first_turn, since=since, cut_short=record.cut_short,
                memory_at=memory_at, held_back=held_back,
                can_read_messages=self._can_read_messages is not None and self._can_read_messages(record.runtime_session_id),
            )
            if record.cut_short:
                # Said once: the next turn after this one starts clean.
                await self._sessions.set_cut_short(self._agent_name, anchor.conversation_id, "")
        facts.model, facts.credential = built.model, built.credential
        # What the turn's model is called with rides on its scope: the tool
        # server lets a call through its model proxy for that account alone.
        facts.scope = replace(facts.scope, credential=built.credential)
        if entitlement is not None and entitlement.agents is not None:
            # Whom the turn may hand a task to rides on its scope: the tool
            # server and the delegation service read it there. A scope that
            # came with a list already (a task's turn, handed the asker's)
            # is narrowed, never widened.
            handed = facts.scope.agents
            facts.scope = replace(
                facts.scope, agents=tuple(a for a in entitlement.agents if handed is None or a in handed),
            )

        # Only a real message can wear the "working on it" mark. A synthetic
        # anchor — a slash command, a widget click, a scheduled run — carries an
        # id the platform never issued, so reacting to it just makes the gateway
        # log a rejection nobody can act on.
        acknowledge = not anchor.synthetic
        if acknowledge:
            await chat.add_reaction(anchor.ref, LOADING_REACTION)
        # A platform with a view of the conversation (Slack's agent session) is
        # told the agent is busy — its indicator, its Stop button — for the turn.
        view = chat if isinstance(chat, ConversationView) else None
        if view is not None:
            await _set_busy(view, anchor.ref, True)
        # The trace posts nothing until the first tool runs, so a turn that
        # only talks leaves no extra message.
        trace = (
            self._tracer.begin(
                record, chat, anchor=None if anchor.synthetic else anchor.ref, gateway=anchor.gateway,
            )
            if self._tracer is not None else None
        )
        interrupted = True  # until the runtime hands back a result
        withheld: Withhold | None = None  # the answer held back, and what goes instead
        log = _TurnLog()
        names = await self._file_names(record.conversation_id)
        observer = self._observer(trace, log, names, anchor, record.conversation_id, facts, fresh, chat, followed)
        # Deltas — and a built-in tool's output — only for a client that
        # follows the turn and asked for them: every other turn asks none,
        # and its runtime sends none.
        deltas = followed.deltas if followed is not None else NO_DELTAS
        # The anchor's scope is the turn's: a batch is one turn, and the newest
        # message is the one whose credentials are freshest. Where the anchor
        # is answered is the turn's too — a card or a widget posted for the
        # turn goes there, not merely to the conversation's standing address —
        # and so is what the engine has to tell the turn on the way (a call
        # now waiting on the person), which goes where the runtime's events do.
        bound = (
            self._turns.bind(
                record.runtime_session_id, facts.scope,
                place=TurnPlace(anchor.gateway, anchor.ref.thread_root_id), events=observer,
            )
            if self._turns is not None
            else contextlib.nullcontext()
        )
        try:
            async with bound:
                result = await self._runtime.run_stateful(
                    profile, record.runtime_session_id, prompt, images=images, on_event=observer,
                    cwd=anchor.cwd or None, deltas=deltas, as_command=bool(command),
                )
                if anchor.output_schema is not None and not facts.stopped:
                    # Held to the shape the caller asked for: once more, with
                    # what did not match, before the answer is called off-schema.
                    try:
                        shaped(result.text, anchor.output_schema)
                    except OffSchema as miss:
                        logger.info("agent turn for %s answered off its schema (%s); asking once more",
                                    record.runtime_session_id, miss.why)
                        result = _joined_runs(result, await self._runtime.run_stateful(
                            profile, record.runtime_session_id, self._reshape_prompt(anchor.output_schema, miss.why),
                            on_event=observer, cwd=anchor.cwd or None, deltas=deltas,
                        ))
                if self._answer_judge is not None and result.text and not facts.stopped:
                    result, withheld = await self._judged(
                        profile, record.runtime_session_id, anchor, result, facts, observer, deltas,
                    )
            interrupted = False
            facts.result = result
        except AgentBusy as exc:
            # Nothing ran: the engine was full. Said as such, and nothing for
            # the next turn to be told — there was no turn.
            logger.warning("agent turn could not start for %s: %s", record.runtime_session_id, exc)
            code, text = notice_for(exc)
            facts.notice = code
            await chat.post_notice(anchor.ref, text, code=code)
            return TurnOutcome.TIMEOUT
        except AgentTimeout as exc:
            if facts.stopped:
                return await self._end_stopped(anchor, chat, facts, "")
            logger.warning(
                "agent turn timed out for %s: %s", record.runtime_session_id, exc
            )
            # The next turn is told what this one did before it was stopped:
            # the runtime's own memory may hold the calls but not the result
            # of the one in flight, and that is the one that may have acted.
            await self._sessions.set_cut_short(
                self._agent_name, anchor.conversation_id, log.cut_short_note(exc)
            )
            code, text = notice_for(exc)
            facts.notice = code
            await chat.post_notice(anchor.ref, text, code=code)
            return TurnOutcome.TIMEOUT
        except AgentError as exc:
            if facts.stopped:
                # The runtime may word the interruption as an error of its own;
                # the person asked for it, and that is what it was.
                return await self._end_stopped(anchor, chat, facts, "")
            # The cause goes to the log in full; what reaches the conversation is
            # which KIND of failure it was, because a notice is an ordinary
            # message everyone present can read.
            logger.exception("agent run failed for %s", record.runtime_session_id)
            self._warn_if_picture_rejected(exc, record)
            code, text = notice_for(exc)
            facts.notice = code
            await chat.post_notice(anchor.ref, text, code=code)
            return TurnOutcome.ERROR
        finally:
            if acknowledge:
                await chat.remove_reaction(anchor.ref, LOADING_REACTION)
            if view is not None:
                await _set_busy(view, anchor.ref, False)
            if trace is not None:
                # Settled before the reply is posted, so in a thread the
                # widget sits above it — and on the timeout and error paths
                # too, so a turn that broke mid-tool still says which tool it
                # was in.
                await trace.end(interrupted=interrupted)

        await self._await_posts(facts)
        await self._sessions.touch(
            self._agent_name, record.conversation_id, engine_turn=anchor.engine_started,
        )
        if facts.stopped:
            return await self._end_stopped(anchor, chat, facts, await self._stopped_text(anchor, result.text, withheld, facts))
        truncated = result.truncated
        if withheld is not None:
            # The application's text in the answer's place — also when the
            # model, asked to write it again, wrote nothing.
            await self._post_withheld(chat, anchor, withheld, max(m.hop_depth for m in fresh) + 1)
            # What the turn answered, to whoever reads it after (the
            # telemetry, the application's after-turn hook): what was posted.
            facts.result = _changed(result, text=withheld.text)
            return TurnOutcome.REPLIED
        if result.text:
            # One hop past the deepest message in the batch, so any agent we
            # mention accounts for the cascade (see LoopGuard).
            hop = max(m.hop_depth for m in fresh) + 1
            await chat.post_reply(anchor.ref, result.text, hop_depth=hop)
            if truncated:
                # Said after the reply, so the person reads what there is first
                # and then why it stops where it does.
                facts.notice = NOTICE_TRUNCATED
                await chat.post_notice(anchor.ref, TRUNCATED_MESSAGE, code=NOTICE_TRUNCATED)
                return TurnOutcome.TRUNCATED
            if anchor.output_schema is not None:
                try:
                    shaped(result.text, anchor.output_schema)
                except OffSchema:
                    # Asked once more and still not the shape: the caller reads
                    # the text as it is and the outcome says what it is not.
                    return TurnOutcome.OFF_SCHEMA
            return TurnOutcome.REPLIED
        if truncated:
            # Not an empty turn: the model had no room left to answer, and
            # telling the person to rephrase would blame the question.
            facts.notice = NOTICE_TRUNCATED
            await chat.post_notice(anchor.ref, TRUNCATED_EMPTY_MESSAGE, code=NOTICE_TRUNCATED)
            return TurnOutcome.TRUNCATED
        if facts.answered or any(call in self._posting_tools for call in result.tool_calls):
            # The silence is deliberate: the turn answered already — before a
            # message it then read — or a tool that posts to the person has
            # put something there (buttons, a form, a panel, a file), and a
            # fallback here would double up on it.
            return TurnOutcome.ACTED
        if result.tool_calls:
            # The agent looked things up and stopped without a word: to the
            # person that is an unanswered question, and the application
            # hears of it the way it hears of an empty turn.
            facts.notice = NOTICE_EMPTY_ANSWER
            await chat.post_notice(anchor.ref, SILENT_TOOLS_MESSAGE, code=NOTICE_EMPTY_ANSWER)
            return TurnOutcome.EMPTY
        # No text AND no tool call: the turn produced nothing at all — nudge the
        # user to rephrase.
        facts.notice = NOTICE_EMPTY_ANSWER
        await chat.post_notice(anchor.ref, EMPTY_ANSWER_MESSAGE, code=NOTICE_EMPTY_ANSWER)
        return TurnOutcome.EMPTY

    # -- internals ----------------------------------------------------------

    async def _file_names(self, conversation_id: str) -> dict[str, str]:
        """The name the person gave each file the conversation received, by
        the path the model sees — read once per turn, for the captions."""
        if self._received_files_of is None or self._captions is None:
            return {}  # nobody to caption for: nothing to read
        try:
            return {r.path: r.name for r in await self._received_files_of(self._agent_name, conversation_id).list()}
        except Exception:  # noqa: BLE001 - a caption must never cost the turn anything
            logger.debug("received files of %s could not be read for the captions", conversation_id, exc_info=True)
            return {}

    def _observer(
        self, trace: ActiveTrace | None, log: _TurnLog, names: Mapping[str, str],
        anchor: IncomingMessage, key: str, facts: _TurnFacts, fresh: list[IncomingMessage], chat: ChatClient,
        followed: FollowedTurn | None = None,
    ) -> EventCallback:
        """The runtime's events, captioned on their way to the trace and noted
        in the turn's own log. A tool call that the runtime reported without a
        caption gets the one the deployment knows for it, so the chat widget
        and a journal say the same thing without each asking; the log is what
        the flow tells the next turn when this one is cut short. A path among
        the arguments that is a file the person sent is captioned by the name
        they gave it (``names``): the caption is for them. Each answer of the
        model is told to the telemetry as the turn's (``ModelCalled``). A
        client following the turn is told every event after the trace — and
        alone told the deltas and the tools' output: the text as it is
        written, the reasoning, what a built-in tool did, go to nothing else,
        not the trace, the log or the telemetry."""
        captions = self._captions
        telemetry = self._telemetry

        def on_event(event: AgentEvent) -> None:
            if isinstance(event, (TextDelta, ThoughtDelta, ToolOutput)):
                held = self._answer_judge is not None and isinstance(event, (TextDelta, ThoughtDelta))
                if followed is not None and not held:
                    followed.on_event(event)
                return
            if isinstance(event, ModelCallEnded) and telemetry is not None:
                self._tell_answer(anchor, key, facts, event)
            if isinstance(event, MessageRead):
                self._mark_read(facts, event.text)
            if isinstance(event, Answered) and event.text:
                # The model's answer to what came before the message it just
                # read: posted now, where the turn answers; the turn goes on.
                # The post is awaited before the turn's own reply (``_turn``).
                hop = max(m.hop_depth for m in fresh) + 1
                facts.posts.append(asyncio.ensure_future(self._post_answered(chat, anchor, event.text, hop, facts)))
            if captions is not None and isinstance(event, ToolStarted) and not event.caption:
                event = replace(event, caption=captions.caption(event.tool, _named(event.args, names)))
            log.record(event)
            if trace is not None:
                trace.on_event(event)
            if followed is not None:
                followed.on_event(event)

        return on_event

    async def _render_prompt(
        self, msgs: list[IncomingMessage], chat: ChatClient, *, first_turn: bool,
        since: datetime | None = None, cut_short: str = "", memory_at: datetime | None = None,
        held_back: Mapping[str, str] | None = None, can_read_messages: bool = False,
    ) -> str:
        """Envelope: who is speaking (+ replayed history). ``held_back``: why
        a picture of this batch was not shown, by its path. ``can_read_messages``:
        whether this turn has the tool that reads a message whole.

        The conversation itself lives in the runtime session, so only sender
        identity travels with each message — vital once multiple people and agents
        share a channel. History is replayed into the prompt (the runtime has no
        history-injection API) in two shapes: on the FIRST turn of a session with
        prior history, the whole transcript; on later turns, only what was posted
        since our last reply — in a channel the agent only runs when mentioned, so
        anything said in between never reached it as a turn. The transcript comes
        from the platform (the thread, the channel) when it has one, else from
        the application's ``HistorySource``; who is asking, from its
        ``ContextSource``, goes ahead of everything."""
        anchor = msgs[-1]
        parts: list[str] = []
        batch_ids = {m.ref.message_id for m in msgs}
        tag = self._envelope_tag()
        if self._context is not None:
            preamble = await self._context.preamble(self._agent_name, anchor)
            if preamble:
                parts.append(f"{_context_open(tag, _LABEL_PREAMBLE)}\n{quoted(preamble)}\n{_context_close(tag)}")
        snippets = await self._backfill_snippets(anchor, chat)
        # What the platform keeps, the agent can read whole by its id; what only
        # the application's record has, it cannot.
        readable = {s.message_id for s in snippets} if can_read_messages else set()
        if self._history is not None and (first_turn and not snippets or memory_at is not None):
            # The platform had nothing to give back — or this process's memory of
            # the conversation is older than the conversation (``memory_at``: it
            # went on in another process, maybe through another gateway), and
            # the application's own record holds what the platform cannot hand
            # back. Only what is newer than that memory is kept below.
            seen = {s.message_id for s in snippets}
            recent = await self._history.recent(self._agent_name, anchor)
            snippets += [s for s in recent if s.message_id not in seen]
        if not first_turn:
            snippets = self._since(snippets, since, memory_at=memory_at)
        if snippets:
            transcript = self._render_transcript(snippets, exclude=batch_ids, readable=readable)
            if transcript:
                label = _LABEL_FIRST_TURN if first_turn else _LABEL_CATCH_UP
                parts.append(f"{_context_open(tag, label)}\n{transcript}\n{_context_close(tag)}")
        if cut_short:
            parts.append(f"{_context_open(tag, _LABEL_CUT_SHORT)}\n{quoted(cut_short)}\n{_context_close(tag)}")
        for m in msgs:
            author = f"@{speaker(m.username)}" if m.username else speaker(m.user_id)
            if m.is_from_bot:
                # Another agent's words: the model is told whose they are, so
                # a handed-on task's answer reads as an agent's, not a person's.
                author = f"{author} (agent)"
            when = f" · {_format_time(m.timestamp)}" if m.timestamp else ""
            lines = []
            if m.quoted is not None:
                label = _LABEL_POINTED_AT.format(author=f"@{speaker(m.quoted.author)}")
                lines.append(f"{_context_open(tag, label)}\n{quoted(m.quoted.text)}\n{_context_close(tag)}")
            if m.event is not None:
                label = m.event.label or _LABEL_EVENT.format(source=speaker(m.event.source))
                lines.append(f"{_context_open(tag, label)}\n{quoted(m.event.text)}\n{_context_close(tag)}")
            lines.append(f"[{author}{when}]: {quoted(m.text, inline=True)}")
            lines += [_attachment_line(a, (held_back or {}).get(a.path, "")) for a in m.attachments]
            parts.append("\n".join(lines))
        return "\n\n".join(parts)

    @staticmethod
    def _warn_if_picture_rejected(error: Exception, record: SessionRecord) -> None:
        """A picture the model backend refuses is not a one-turn problem: the
        session replays its history, so the same request fails from then on. The
        engine only shows pictures it has verified, so reaching this means the
        backend refused one it accepts the format of (an enormous one, say) —
        say so plainly, with the way out. Not for a runtime that could not be
        started at all (``AgentUnavailable``): the model said nothing then, and
        a host's "the image is out of date" is a container image."""
        if isinstance(error, AgentUnavailable):
            return
        if not any(word in str(error).lower() for word in _IMAGE_ERROR_WORDS):
            return
        logger.error(
            "the model backend refused a picture in session %s. Its history "
            "replays on every turn, so this conversation will keep failing until "
            "it is reset: `python -m crucible.sessions_cli delete %s %s`",
            record.runtime_session_id, record.agent, record.conversation_id,
        )

    async def _inline_images(self, msgs: list[IncomingMessage]) -> tuple[list[PromptImage], dict[str, str]]:
        """Pictures from this batch, for runtimes that can look at them, and
        why any picture was held back, by its path.

        Newest first and capped in count and size: a model backend rejects large
        inline images, and everything attached is named by path in the prompt
        anyway, so leaving one out costs the agent nothing but a read. One whose
        pixels are past the limit — or whose header says none — is held back
        with words in its line: the runtime decodes a picture whole, and reading
        it by path would do the same."""
        images: list[PromptImage] = []
        held_back: dict[str, str] = {}
        for msg in reversed(msgs):
            for attachment in msg.attachments:
                if len(images) >= self._max_inline_images:
                    return images, held_back
                if not attachment.is_image:
                    continue
                if attachment.size > self._inline_image_max_bytes:
                    logger.info(
                        "not showing %s inline (%d bytes); the path is in the prompt",
                        attachment.name, attachment.size,
                    )
                    continue
                try:
                    data = await asyncio.to_thread(Path(attachment.path).read_bytes)
                except OSError as exc:
                    logger.warning("could not read attachment %s: %s", attachment.path, exc)
                    continue
                # Trust the bytes, not the label: a file that only claims to be a
                # picture would be rejected by the model backend on this turn AND
                # on every later one, since the session replays its history.
                actual = sniff_image(data)
                if not actual:
                    logger.warning(
                        "%s is not a picture the runtime can read despite its %s type; "
                        "the path is in the prompt", attachment.name, attachment.mime,
                    )
                    continue
                size = image_dimensions(data)
                if size is None or size[0] * size[1] > self._inline_image_max_pixels:
                    held_back[attachment.path] = (
                        "not shown: its size in pixels does not read, so do not open it as an image"
                        if size is None else
                        f"not shown: {size[0]} × {size[1]} pixels, more than a picture may unpack to "
                        "here — do not open it as an image"
                    )
                    logger.warning("not showing %s inline: %s", attachment.name, held_back[attachment.path])
                    continue
                images.append(PromptImage(data=data, mime=actual))
        return images, held_back

    async def _backfill_snippets(
        self, msg: IncomingMessage, chat: ChatClient
    ) -> list[PostSnippet]:
        root_id = msg.ref.thread_root_id
        if msg.kind == KIND_THREAD and root_id and root_id != msg.ref.message_id:
            return await chat.get_thread_posts(msg.ref)
        if msg.kind == KIND_CHANNEL:
            return await chat.get_recent_posts(
                msg.channel_id, limit=_CHANNEL_BACKFILL_LIMIT
            )
        return []

    def _since(
        self,
        snippets: list[PostSnippet],
        since: datetime | None,
        *,
        memory_at: datetime | None = None,
    ) -> list[PostSnippet]:
        """Catch-up filter: only messages posted after ``since``, and not our own
        — those are already in the runtime session — unless they are newer than
        this process's memory of the conversation (``memory_at``): then they
        were said elsewhere, and the memory here does not have them. A snippet
        without a timestamp can't be placed in time, so it is left out rather
        than replayed on every turn."""
        if since is None:
            return []
        return [
            s
            for s in snippets
            if s.timestamp is not None
            and s.timestamp > since
            and (
                s.user_id not in self._own_user_ids
                or (memory_at is not None and s.timestamp > memory_at)
            )
        ]

    def _render_transcript(self, snippets: list[PostSnippet], *, exclude: set[str], readable: set[str]) -> str:
        """The history as prompt lines, the newest that fit the budget. A cut
        message names the call that reads it whole when its id is in
        ``readable``; otherwise it says only how much is not shown."""

        def line(s: PostSnippet, limit: int) -> str:
            mark = (
                (lambda left: _READABLE_CUT_MARK.format(left=left, message_id=s.message_id))
                if s.message_id in readable else None
            )
            when = f" · {_format_time(s.timestamp)}" if s.timestamp else ""
            return f"[@{speaker(s.username)}{when}]: {quoted(cut_message(s.text, limit, mark), inline=True)}"

        shown = [s for s in snippets if s.message_id not in exclude]
        return "\n".join(
            fit_newest(shown, line, budget=self._history_max_chars, item_max=self._history_message_max_chars)
        )

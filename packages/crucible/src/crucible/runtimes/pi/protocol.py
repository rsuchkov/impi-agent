# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pi RPC JSONL protocol: command encoders and event decoders.

Pure functions only (no I/O), so this layer is trivially unit-testable. pi's
RPC mode is a line-delimited protocol: each command (stdin) and each event or
response (stdout) is one JSON object on a single `\\n`-terminated line.

Commands carry an optional ``id`` that pi echoes back in the matching
``{"type": "response", ...}`` line, which is how we correlate request/response.
Events (agent_start, message_update, tool_execution_*, agent_end, ...) stream
asynchronously without an ``id``.
"""

import base64
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from crucible.ports.agent.runtime import PromptImage
from crucible.runtimes.pi.errors import PiProtocolError

# --- Command types (bot -> pi, written to stdin) ---------------------------
CMD_PROMPT = "prompt"
CMD_FOLLOW_UP = "follow_up"
# Delivered after the current assistant turn's tool calls, before the next
# model call — unlike a follow-up, which waits until the agent stops.
CMD_STEER = "steer"
CMD_ABORT = "abort"
# Drop what is queued for the model and not yet read (steers, follow-ups).
CMD_CLEAR_QUEUE = "clear_queue"

# --- Event/response types (pi -> bot, read from stdout) --------------------
EV_RESPONSE = "response"
EV_AGENT_START = "agent_start"
EV_AGENT_END = "agent_end"
# The runtime will not continue on its own: no retry, no recovery after an
# overflowed context, no compaction retry, nothing queued. What ends a turn.
EV_AGENT_SETTLED = "agent_settled"
# What a response to a prompt says happened to it: "handled" = an extension
# consumed it and no run starts, so nothing will settle either.
DISPOSITION_HANDLED = "handled"
EV_TURN_START = "turn_start"
EV_TURN_END = "turn_end"
# A message entered the model's context: the prompt, a steer the loop picked
# up (``role: user`` with its text), the model's own answer, a tool's result.
EV_MESSAGE_START = "message_start"
EV_MESSAGE_UPDATE = "message_update"
EV_TOOL_EXECUTION_START = "tool_execution_start"
EV_TOOL_EXECUTION_END = "tool_execution_end"
EV_EXTENSION_UI_REQUEST = "extension_ui_request"

# Assistant streaming sub-events (inside message_update.assistantMessageEvent).
# Current pi emits text_start/text_delta/text_end (completed text in
# text_end.content); older builds emitted a single text_done. The answer is
# aggregated from completed text only, accepting both; the deltas — of text
# and of thinking — go out as they come only when the turn asked for them.
ASSISTANT_TEXT_END = "text_end"
ASSISTANT_TEXT_DONE = "text_done"
ASSISTANT_TEXT_DELTA = "text_delta"
ASSISTANT_THINKING_DELTA = "thinking_delta"

def new_command_id() -> str:
    return uuid.uuid4().hex


def _encode(command: dict[str, Any]) -> str:
    """Serialize a command to a single JSONL line (with trailing newline)."""
    return json.dumps(command, ensure_ascii=False) + "\n"


def _images_field(images: Sequence[PromptImage]) -> list[dict[str, str]]:
    """Neutral prompt images -> pi's ImageContent blocks (base64 payload).

    pi accepts `images` on prompt/steer/follow_up; there is no channel for any
    other kind of file, which is why non-images are named by path in the message
    text instead."""
    return [
        {
            "type": "image",
            "data": base64.b64encode(image.data).decode("ascii"),
            "mimeType": image.mime,
        }
        for image in images
    ]


def encode_prompt(
    message: str, *, command_id: str, images: Sequence[PromptImage] = ()
) -> str:
    command: dict[str, Any] = {"id": command_id, "type": CMD_PROMPT, "message": message}
    if images:
        command["images"] = _images_field(images)
    return _encode(command)


def encode_steer(message: str, *, command_id: str) -> str:
    """A steering message: what the engine says to a model mid-turn and wants
    read before its next call, not after the run (that is a follow-up)."""
    return _encode({"id": command_id, "type": CMD_STEER, "message": message})


def encode_follow_up(
    message: str, *, command_id: str, images: Sequence[PromptImage] = ()
) -> str:
    command: dict[str, Any] = {
        "id": command_id,
        "type": CMD_FOLLOW_UP,
        "message": message,
    }
    if images:
        command["images"] = _images_field(images)
    return _encode(command)


def encode_abort(*, command_id: str) -> str:
    return _encode({"id": command_id, "type": CMD_ABORT})


def encode_clear_queue(*, command_id: str) -> str:
    return _encode({"id": command_id, "type": CMD_CLEAR_QUEUE})


def encode_extension_ui_response(
    request_id: str,
    *,
    value: Any = None,
    confirmed: bool | None = None,
    cancelled: bool | None = None,
) -> str:
    """Reply to an `extension_ui_request` (e.g. an approval dialog)."""
    command: dict[str, Any] = {"type": "extension_ui_response", "id": request_id}
    if value is not None:
        command["value"] = value
    if confirmed is not None:
        command["confirmed"] = confirmed
    if cancelled is not None:
        command["cancelled"] = cancelled
    return _encode(command)


@dataclass(frozen=True)
class PiEvent:
    """A parsed inbound line from pi (an event or a command response)."""

    type: str
    raw: dict[str, Any]

    @property
    def id(self) -> str | None:
        return self.raw.get("id")

    @property
    def is_response(self) -> bool:
        return self.type == EV_RESPONSE

    @property
    def success(self) -> bool | None:
        return self.raw.get("success")

    @property
    def disposition(self) -> str:
        """A prompt's response: what happened to it ("started", "queued",
        "handled"); "" when the runtime does not say."""
        data = self.raw.get("data")
        return str(data.get("disposition") or "") if isinstance(data, dict) else ""

    @property
    def error(self) -> str | None:
        return self.raw.get("error")


def parse_line(line: str) -> PiEvent:
    """Parse one stdout line into a ``PiEvent``.

    Strips an optional trailing ``\\r`` (CRLF tolerance). A line is what the
    transport cut at ``\\n``; a Unicode line separator (U+2028, U+2029) inside
    it is a character of a JSON string, which the runtime writes as it is.
    """
    stripped = line.rstrip("\r\n")
    if not stripped.strip():
        raise PiProtocolError("Empty line")

    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise PiProtocolError(f"Invalid JSON line: {exc}") from exc

    if not isinstance(obj, dict):
        raise PiProtocolError(f"Expected a JSON object, got {type(obj).__name__}")

    event_type = obj.get("type")
    if not isinstance(event_type, str):
        raise PiProtocolError("Line is missing a string 'type' field")

    return PiEvent(type=event_type, raw=obj)


def assistant_event(event: PiEvent) -> dict[str, Any] | None:
    """Return the assistantMessageEvent payload of a message_update, if any."""
    if event.type != EV_MESSAGE_UPDATE:
        return None
    payload = event.raw.get("assistantMessageEvent")
    return payload if isinstance(payload, dict) else None


def completed_text(event: PiEvent) -> str | None:
    """Completed text of one content block (text_end / legacy text_done)."""
    payload = assistant_event(event)
    if payload and payload.get("type") in (ASSISTANT_TEXT_END, ASSISTANT_TEXT_DONE):
        content = payload.get("content")
        return content if isinstance(content, str) else None
    return None


def text_delta(event: PiEvent) -> str | None:
    """The piece of answer text a ``text_delta`` carries; None for any other event."""
    return _delta_of(event, ASSISTANT_TEXT_DELTA)


def thinking_delta(event: PiEvent) -> str | None:
    """The piece of reasoning a ``thinking_delta`` carries; None for any other event."""
    return _delta_of(event, ASSISTANT_THINKING_DELTA)


def _delta_of(event: PiEvent, kind: str) -> str | None:
    payload = assistant_event(event)
    if payload and payload.get("type") == kind:
        delta = payload.get("delta")
        return delta if isinstance(delta, str) else None
    return None


def user_message_text(event: PiEvent) -> str | None:
    """The text of a ``message_start`` whose message is the user's — a prompt
    or a steer the loop just picked up; None for any other event or role."""
    if event.type != EV_MESSAGE_START:
        return None
    message = event.raw.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
        )
    return None


def tool_name(event: PiEvent) -> str | None:
    """Tool name carried by tool_execution_start/end events."""
    if event.type not in (EV_TOOL_EXECUTION_START, EV_TOOL_EXECUTION_END):
        return None
    # pi nests tool metadata under a few possible keys depending on build.
    for key in ("toolName", "name"):
        value = event.raw.get(key)
        if isinstance(value, str):
            return value
    tool = event.raw.get("tool")
    if isinstance(tool, dict):
        name = tool.get("name")
        if isinstance(name, str):
            return name
    return None


def tool_call_id(event: PiEvent) -> str:
    """The id pairing a tool_execution_start with its _end; "" when the build
    sends none (older fixtures do), in which case callers pair by name."""
    value = event.raw.get("toolCallId")
    return value if isinstance(value, str) else ""


def tool_args(event: PiEvent) -> dict[str, Any]:
    """The call's arguments, on tool_execution_start only. The parsed object as
    the model wrote it — never a string to be parsed again here."""
    value = event.raw.get("args")
    return dict(value) if isinstance(value, dict) else {}


def tool_result(event: PiEvent) -> Any:
    """The call's result, on tool_execution_end only (``content``, ``details``),
    as the runtime sent it; None when there is none."""
    return event.raw.get("result")


def tool_is_error(event: PiEvent) -> bool:
    """Whether a tool_execution_end reports failure. Absent means it succeeded:
    the runtime sets the flag only when it means it."""
    return event.raw.get("isError") is True


# A model called through the engine's model proxy is registered in the process
# under a provider of its own, the built-in provider's name with this suffix
# (``extension/modelproxy.ts``): pi would otherwise prefer a login stored for
# the provider itself — the deployment's own account — over the proxy's key.
# The engine spells the ref on the way in and reads it back on the way out, so
# the rest of the engine knows the model by its own name.
PROXIED_PROVIDER_SUFFIX = "-via-engine"


def proxied_ref(ref: str) -> str:
    """``provider/model`` as the process knows it when the model is proxied."""
    provider, _, model = ref.partition("/")
    return f"{provider}{PROXIED_PROVIDER_SUFFIX}/{model}"


def unproxied_ref(ref: str) -> str:
    """``provider/model`` as the engine knows it, whatever the process called it."""
    provider, sep, model = ref.partition("/")
    if provider.endswith(PROXIED_PROVIDER_SUFFIX):
        provider = provider[: -len(PROXIED_PROVIDER_SUFFIX)]
    return f"{provider}{sep}{model}"

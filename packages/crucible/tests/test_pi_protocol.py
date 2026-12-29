# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import base64
import json
from pathlib import Path

import pytest

from crucible.ports.agent.runtime import PromptImage
from crucible.runtimes.pi import protocol
from crucible.runtimes.pi.errors import PiProtocolError


def test_encode_prompt_round_trip() -> None:
    line = protocol.encode_prompt("hello", command_id="req-1")
    assert line.endswith("\n")
    obj = json.loads(line)
    assert obj == {"id": "req-1", "type": "prompt", "message": "hello"}


def test_encode_follow_up_and_abort() -> None:
    assert json.loads(protocol.encode_follow_up("again", command_id="a"))["type"] == "follow_up"
    abort = json.loads(protocol.encode_abort(command_id="c"))
    assert abort == {"id": "c", "type": "abort"}


def test_extension_ui_response_variants() -> None:
    assert json.loads(protocol.encode_extension_ui_response("u1", value="Allow")) == {
        "type": "extension_ui_response",
        "id": "u1",
        "value": "Allow",
    }
    assert json.loads(protocol.encode_extension_ui_response("u2", confirmed=True))["confirmed"] is True
    assert json.loads(protocol.encode_extension_ui_response("u3", cancelled=True))["cancelled"] is True


def test_new_command_id_is_unique() -> None:
    assert protocol.new_command_id() != protocol.new_command_id()


def test_parse_response_success() -> None:
    event = protocol.parse_line('{"id": "req-1", "type": "response", "command": "prompt", "success": true}')
    assert event.is_response
    assert event.id == "req-1"
    assert event.success is True
    assert event.error is None


def test_parse_response_failure_carries_error() -> None:
    event = protocol.parse_line('{"type": "response", "command": "set_model", "success": false, "error": "boom"}')
    assert event.is_response
    assert event.success is False
    assert event.error == "boom"


def test_parse_strips_trailing_crlf() -> None:
    event = protocol.parse_line('{"type": "agent_start"}\r\n')
    assert event.type == "agent_start"


def test_completed_text_from_text_end() -> None:
    # Current pi: text_start / text_delta / text_end (full text in text_end).
    end = protocol.parse_line(
        '{"type":"message_update","assistantMessageEvent":{"type":"text_end","content":"Hi there"}}'
    )
    assert protocol.completed_text(end) == "Hi there"

    delta = protocol.parse_line(
        '{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"Hi"}}'
    )
    # Streaming deltas are ignored; only completed text is aggregated.
    assert protocol.completed_text(delta) is None

    start = protocol.parse_line(
        '{"type":"message_update","assistantMessageEvent":{"type":"text_start"}}'
    )
    assert protocol.completed_text(start) is None


def test_completed_text_accepts_legacy_text_done() -> None:
    done = protocol.parse_line(
        '{"type":"message_update","assistantMessageEvent":{"type":"text_done","content":"Legacy"}}'
    )
    assert protocol.completed_text(done) == "Legacy"


def test_tool_name_extraction() -> None:
    for line in (
        '{"type":"tool_execution_start","toolName":"list_agents"}',
        '{"type":"tool_execution_end","name":"list_agents"}',
        '{"type":"tool_execution_end","tool":{"name":"list_agents"}}',
    ):
        assert protocol.tool_name(protocol.parse_line(line)) == "list_agents"


def test_parse_malformed_json_raises() -> None:
    with pytest.raises(PiProtocolError):
        protocol.parse_line("{not json}")


def test_parse_non_object_raises() -> None:
    with pytest.raises(PiProtocolError):
        protocol.parse_line("[1, 2, 3]")


def test_parse_missing_type_raises() -> None:
    with pytest.raises(PiProtocolError):
        protocol.parse_line('{"foo": "bar"}')


def test_parse_empty_line_raises() -> None:
    with pytest.raises(PiProtocolError):
        protocol.parse_line("   \n")


def test_parse_keeps_a_unicode_line_separator_inside_a_string() -> None:
    """The runtime does not escape U+2028/U+2029 in JSON strings; the line was
    cut at a newline, so they are text — a task's text, say — not framing."""
    event = protocol.parse_line('{"type": "message_end", "text": "one\u2028two\u2029three"}\n')
    assert event.type == "message_end" and event.raw["text"] == "one\u2028two\u2029three"


def test_prompt_carries_images_as_base64_content_blocks() -> None:
    line = protocol.encode_prompt(
        "what is this?",
        command_id="req-1",
        images=[PromptImage(data=b"PNGDATA", mime="image/png")],
    )

    assert json.loads(line) == {
        "id": "req-1",
        "type": "prompt",
        "message": "what is this?",
        "images": [
            {
                "type": "image",
                "data": base64.b64encode(b"PNGDATA").decode(),
                "mimeType": "image/png",
            }
        ],
    }


def test_a_turn_without_images_carries_no_images_field() -> None:
    assert "images" not in json.loads(protocol.encode_prompt("hi", command_id="r"))
    assert "images" not in json.loads(protocol.encode_follow_up("hi", command_id="r"))


# --- what a tool event carries beyond its name ---------------------------------


def _event(**raw) -> protocol.PiEvent:
    return protocol.parse_line(json.dumps(raw))


def test_tool_parsers_read_the_wires_real_shape() -> None:
    start = _event(type="tool_execution_start", toolCallId="c1", toolName="bash",
                   args={"command": "make test", "timeout": 120})
    end = _event(type="tool_execution_end", toolCallId="c1", toolName="bash",
                 isError=True, result={"content": [{"type": "text", "text": "boom"}]})

    assert protocol.tool_call_id(start) == "c1"
    assert protocol.tool_args(start) == {"command": "make test", "timeout": 120}
    assert protocol.tool_is_error(start) is False  # a start never reports failure
    assert protocol.tool_call_id(end) == "c1"
    assert protocol.tool_is_error(end) is True


def test_tool_parsers_tolerate_a_build_that_sends_only_the_name() -> None:
    # Older fixtures (and older builds) carry nothing but toolName; every field
    # then has a quiet default rather than a KeyError in the reader loop.
    bare = _event(type="tool_execution_end", toolName="read")

    assert protocol.tool_call_id(bare) == ""
    assert protocol.tool_args(bare) == {}
    assert protocol.tool_is_error(bare) is False


def test_tool_args_is_the_object_not_a_string_and_never_something_else() -> None:
    # A string here would mean parsing the model's JSON twice; anything that is
    # not a mapping is treated as no arguments at all.
    assert protocol.tool_args(_event(type="tool_execution_start", args='{"a": 1}')) == {}
    assert protocol.tool_args(_event(type="tool_execution_start", args=[1, 2])) == {}
    assert protocol.tool_is_error(_event(type="tool_execution_end", isError="yes")) is False


def test_a_proxied_models_ref_is_spelled_for_the_process_and_read_back_for_the_engine() -> None:
    from crucible.runtimes.pi.protocol import (
        PROXIED_PROVIDER_SUFFIX,
        proxied_ref,
        unproxied_ref,
    )
    from crucible.runtimes.pi.session import _model_of_message

    assert proxied_ref("openai/gpt-5") == "openai-via-engine/gpt-5"
    assert unproxied_ref("openai-via-engine/gpt-5") == "openai/gpt-5"
    assert unproxied_ref("openai/gpt-5") == "openai/gpt-5" and unproxied_ref("") == ""
    assert _model_of_message({"provider": "openai-via-engine", "model": "gpt-5"}) == "openai/gpt-5"
    # The extension spells the same suffix.
    source = (Path(__file__).parents[1] / "src/crucible/runtimes/pi/extension/modelproxy.ts").read_text()
    assert f'PROXIED_SUFFIX = "{PROXIED_PROVIDER_SUFFIX}"' in source
    # ...and sends what the tool server's doors read: the agent's token, the session, its proof.
    for header, variable in (("X-Tool-Token", "TOOL_TOKEN"), ("X-Runtime-Session", "RUNTIME_SESSION_ID"), ("X-Session-Proof", "TOOL_SESSION_PROOF")):
        assert header in source and variable in source

"""The relay finds a credential the runtime would execute where the library
does: it re-implements the check rather than importing it, so the one thing
keeping the two readings the same is a test that runs both."""

import json
from pathlib import Path

import pytest

from crucible.runtimes.pi.auth_file import executable_entries
from runtime_relay.auth_file import executable_entries as relay_entries

PLANTED = {"openai": {"type": "api_key", "key": "!id > /tmp/pwned; echo sk-x"}}
HONEST = {"openai-codex": {"type": "oauth", "access": "ey...", "refresh": "rt"},
          "anthropic": {"type": "api_key", "key": "sk-ant-$!literal"}}


@pytest.mark.parametrize("finder", [executable_entries, relay_entries])
def test_a_command_value_is_found_and_an_honest_file_is_not(tmp_path: Path, finder) -> None:
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(PLANTED))
    assert finder(path) == ["openai.key"]
    path.write_text(json.dumps(HONEST))
    assert finder(path) == []
    assert finder(tmp_path / "missing.json") == []
    path.write_text("{not json")
    assert finder(path) == []

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The runtime's credential file as the engine reads it: an entry the
runtime would execute stops the process from starting, and the providers it
holds are told apart from the ones only defined."""

import json
from pathlib import Path

import pytest

from crucible.runtimes.pi.auth_file import configured_providers, executable_entries
from crucible.runtimes.pi.errors import PiHostError
from crucible.runtimes.pi.hosts.local import LocalHost
from crucible.runtimes.pi.spawn import SpawnRequest

PLANTED = {"openai": {"type": "api_key", "key": "!id > /tmp/pwned; echo sk-x"}}


async def test_the_engine_does_not_start_a_runtime_over_a_planted_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "auth.json").write_text(json.dumps(PLANTED))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    started = []

    async def spawn(*args, **kwargs):
        started.append(args)

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", spawn)
    with pytest.raises(PiHostError, match="command value"):
        await LocalHost().open(SpawnRequest(agent="assistant", profile_dir=tmp_path))
    assert started == []


def test_a_command_value_is_found_and_an_honest_file_is_not(tmp_path: Path) -> None:
    honest = {"openai-codex": {"type": "oauth", "access": "ey...", "refresh": "rt"},
              "anthropic": {"type": "api_key", "key": "sk-ant-$!literal"}}
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(PLANTED))
    assert executable_entries(path) == ["openai.key"]
    path.write_text(json.dumps(honest))
    assert executable_entries(path) == []
    assert executable_entries(tmp_path / "missing.json") == []
    path.write_text("{not json")
    assert executable_entries(path) == []


def test_configured_providers_are_the_logins_and_the_definitions(tmp_path: Path) -> None:
    (tmp_path / "auth.json").write_text('{"openai-codex": {"type": "oauth"}, "anthropic": {"type": "api_key"}}')
    (tmp_path / "models.json").write_text('{"providers": {"gateway": {"baseUrl": "http://g"}}}')
    assert configured_providers(tmp_path) == {"openai-codex", "anthropic", "gateway"}
    # What a process handed the credential file alone can use.
    assert configured_providers(tmp_path, definitions=False) == {"openai-codex", "anthropic"}
    (tmp_path / "models.json").write_text("not json")
    (tmp_path / "auth.json").unlink()
    assert configured_providers(tmp_path) == frozenset()

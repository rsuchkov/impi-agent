# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ACP adapters as npm lays them out, for tests: staged in a directory of
the test's own — the adapter packages with their bins, and stand-ins for the
CLIs they drive that answer a login question the way the real ones do."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


def staged_claude_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cli: str = "") -> Path:
    """A node_modules the way npm lays the adapter out: the adapter package with
    its bin, and the SDK's platform package with the ``claude`` binary."""
    root = tmp_path / "node_modules"
    adapter = root / "@agentclientprotocol" / "claude-agent-acp"
    (adapter / "dist").mkdir(parents=True)
    (adapter / "package.json").write_text(json.dumps({"name": "@agentclientprotocol/claude-agent-acp", "version": "0.115.0"}))
    (adapter / "dist" / "index.js").write_text("#!/usr/bin/env node\n")
    (root / ".bin").mkdir()
    (root / ".bin" / "claude-agent-acp").symlink_to(adapter / "dist" / "index.js")
    (adapter / "dist" / "index.js").chmod(0o755)
    if cli:
        platform = root / "@anthropic-ai" / "claude-agent-sdk-linux-x64"
        platform.mkdir(parents=True)
        (platform / "claude").write_text(cli)
        (platform / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / '.bin'}{os.pathsep}{os.environ['PATH']}")
    return root


FAKE_CLAUDE_CLI = """#!/bin/sh
# claude auth status --json, as the real one answers: a key in the environment
# is a way in, a credentials file in the home is a subscription, else nothing
# (and exit 1, as the real one does when nobody is signed in).
[ "$1 $2 $3" = "auth status --json" ] || { echo "unexpected: $*" >&2; exit 2; }
if [ -n "$ANTHROPIC_API_KEY" ]; then echo '{"loggedIn": true, "authMethod": "api_key", "apiProvider": "firstParty"}'; exit 0; fi
if [ -f "$CLAUDE_CONFIG_DIR/.credentials.json" ]; then
  echo '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "max", "email": "nobody@example.invalid"}'; exit 0
fi
echo '{"loggedIn": false, "authMethod": "none"}'; exit 1
"""


def staged_codex_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cli: str = "") -> Path:
    """A node_modules the way npm lays the Codex adapter out: the adapter
    package with its bin, and ``@openai/codex`` with its own beside it."""
    root = tmp_path / "node_modules"
    adapter = root / "@agentclientprotocol" / "codex-acp"
    (adapter / "dist").mkdir(parents=True)
    (adapter / "package.json").write_text(json.dumps({"name": "@agentclientprotocol/codex-acp", "version": "2.16.1"}))
    (adapter / "dist" / "index.js").write_text("#!/usr/bin/env node\n")
    (adapter / "dist" / "index.js").chmod(0o755)
    (root / ".bin").mkdir()
    (root / ".bin" / "codex-acp").symlink_to(adapter / "dist" / "index.js")
    if cli:
        codex = root / "@openai" / "codex" / "bin"
        codex.mkdir(parents=True)
        (codex / "codex.js").write_text(cli)
        (codex / "codex.js").chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / '.bin'}{os.pathsep}{os.environ['PATH']}")
    return root


FAKE_CODEX_CLI = """#!/bin/sh
# codex login status, as the real one answers on its stderr: a ChatGPT sign-in
# or a stored key in the home, else "Not logged in" and exit 1. A key in the
# environment is not a sign-in to it.
[ "$1 $2" = "login status" ] || { echo "unexpected: $*" >&2; exit 2; }
echo "WARNING: proceeding, even though we could not create PATH aliases" >&2
case "$(cat "$CODEX_HOME/auth.json" 2>/dev/null)" in
  chatgpt) echo "Logged in using ChatGPT" >&2; exit 0 ;;
  key) echo "Logged in using an API key - sk-proj-***ABCD" >&2; exit 0 ;;
esac
echo "Not logged in" >&2; exit 1
"""

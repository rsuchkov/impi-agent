# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The programs this driver speaks ACP to, one per runtime.

ACP's own word: an *adapter* wraps a runtime's agent loop and speaks the
protocol on its stdio. What the protocol leaves to each — the executable, the
environment its account and settings live in, the names of its built-in tools,
the options a session takes — is an ``Adapter`` here; the driver itself knows
only the protocol."""

from crucible.runtimes.acp.adapters.antigravity import AntigravityAdapter
from crucible.runtimes.acp.adapters.base import Adapter
from crucible.runtimes.acp.adapters.claude import ClaudeAdapter
from crucible.runtimes.acp.adapters.codex import CodexAdapter

__all__ = ["Adapter", "AntigravityAdapter", "ClaudeAdapter", "CodexAdapter"]

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A sample of the agents a deployment runs, for a test that needs a
directory with somebody in it: ``StaticDirectory(SAMPLE_AGENTS)``."""

from crucible.ports.chat.directory import AgentInfo

SAMPLE_AGENTS = [
    AgentInfo("assistant", "personal-assistant", "helps", "assistant-bot", "uid-a"),
    AgentInfo("developer", "developer", "codes", "developer-bot", "uid-d"),
]

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a setting's raw text must be, checked: each function reads one value
as the environment spells it — a CSV, a word, a map — and answers it parsed,
or raises ``ValueError`` naming the key it was given, so the operator is told
which line of the configuration to look at. A check takes its key because it
is asked twice: of a setting as the settings load, and of the per-agent key
that repeats it (``DM_REPLIES``, ``AGENTS_DM_REPLIES__<AGENT>``). A check of
one setting alone lives beside that setting, in its part.
"""

from __future__ import annotations

import re

from crucible.ports.agent.inherited_env import check_inherited_env
from crucible.ports.agent.model_ref import check_model_ref
from crucible.ports.chat.gateway import (
    DM_REPLIES,
)


def checked_ports(key: str, raw: str) -> tuple[int, ...]:
    """A CSV of TCP ports as ints, each once, or ``ValueError`` naming the key."""
    ports: list[int] = []
    for item in (p.strip() for p in raw.split(",") if p.strip()):
        if not item.isdigit() or not 0 < int(item) < 65536:
            raise ValueError(f"{key}: {item!r} is not a TCP port (1–65535)")
        if int(item) not in ports:
            ports.append(int(item))
    return tuple(ports)


def checked_env_names(key: str, raw: str, reserved: tuple[str, ...]) -> list[str]:
    """The names a CSV setting lists, each one a name or family a runtime
    process may inherit — or ValueError naming ``key``."""
    names = [n.strip() for n in raw.split(",") if n.strip()]
    for name in names:
        try:
            check_inherited_env(name, reserved=reserved)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
    return names


# An emoji name as Slack and Mattermost spell one ("white_check_mark", "+1",
# "-1"), and a command word as a slash command takes it.
_EMOJI_NAME = re.compile(r"^[a-z0-9_+-]+$")
_COMMAND_WORD = re.compile(r"^[a-z0-9_-]+$")


def checked_bool(key: str, raw: str) -> bool:
    """A per-agent boolean as pydantic reads one — true/false, 1/0, yes/no,
    on/off — or ValueError naming the key."""
    word = raw.strip().lower()
    if word in ("true", "1", "yes", "on", "t", "y"):
        return True
    if word in ("false", "0", "no", "off", "f", "n", ""):
        return False
    raise ValueError(f"{key}: {raw!r} is not a boolean (true/false)")


def checked_dm_replies(key: str, raw: str) -> str:
    """``top`` or ``thread`` — or ValueError naming the key."""
    word = raw.strip().lower()
    if word not in DM_REPLIES:
        raise ValueError(f"{key}: {raw!r} is not a place to answer; one of {', '.join(DM_REPLIES)}")
    return word


def checked_reaction_commands(key: str, raw: str) -> dict[str, str]:
    """The emoji -> command map a CSV setting spells, ``emoji=command`` or a
    bare ``emoji`` (then the command is the emoji's name) — or ValueError
    naming ``key``."""
    commands: dict[str, str] = {}
    for part in (p.strip() for p in raw.split(",") if p.strip()):
        emoji, _, command = part.partition("=")
        emoji, command = emoji.strip().strip(":").lower(), command.strip().lstrip("/")
        if not _EMOJI_NAME.match(emoji):
            raise ValueError(f"{key}: {emoji!r} is not an emoji name (letters, digits, _ + -)")
        command = command or emoji
        if not _COMMAND_WORD.match(command):
            raise ValueError(f"{key}: {command!r} is not a command word (letters, digits, _ -)")
        commands[emoji] = command
    return commands


def checked_model_refs(key: str, raw: str) -> tuple[str, ...]:
    """The provider/model references a CSV setting lists — or ValueError
    naming ``key``."""
    refs: list[str] = []
    for part in (p for p in raw.split(",") if p.strip()):
        try:
            refs.append(check_model_ref(part))
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
    return tuple(refs)

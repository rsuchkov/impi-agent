# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AgentProcessScopes: the paths an agent's runtime process may touch.

The default answer to ``ports.agent.confinement.ProcessScopes`` for an
application whose agents are profiles (``AgentSpec``) with a files directory
each. Every confined process reads its profile and the skill library, and
writes whatever its profile declares beyond that. What else it writes depends
on the level:

* ``agent`` — the agent's files directory and the agent's scratch ``TMPDIR``
  and ``HOME``, shared by all its conversations;
* ``conversation`` — that conversation's own files directory and its own
  ``TMPDIR`` and ``HOME``. A memoryless run (a scheduled task) gets a scratch
  directory of its own and no files directory: it has no conversation.
  Scratch space is scratch: a memoryless run's goes when its process ends, a
  conversation's a day after its last process ended.

The directories an agent shares with others (``AgentSpec.shared_dirs``): one
per name under the application's root, writable at the ``conversation`` and
``agent`` levels (a process at ``off`` is not confined and is told nothing),
each named to the process in a variable of its own (``shared_dir_env``, the
prefix the application chooses and the directory's name). The network, when
the application restricts it (``network_ports``): the deployment's ports plus
the agent's own, at every level. What the runtime
itself needs (its program, its memory, its tool server's port) the runtime
adds; what is in neither list the process cannot reach.
"""

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from crucible.confinement import ProcessScope
from crucible.ports.agent.confinement import ConfinementLevel, check_confinement_level
from crucible.ports.agent.errors import AgentUnavailable
from crucible.ports.agent.spec import AgentSpec
from crucible.private_files import private_dir

logger = logging.getLogger(__name__)

# A conversation's scratch outlives its process — the next one finds its HOME
# (caches, a tool's config) — for a day after the last one ended. One left by a
# process that never said it ended (the application stopped mid-run) goes by
# the same age.
_RUN_PREFIX = "run-"
_SCRATCH_KEPT_S = 24 * 3600
# The agent level's own scratch, beside the per-conversation directories.
_AGENT_SCRATCH = frozenset({"tmp", "home"})


async def _no_conversation_files(_agent: str, _session_id: str) -> Path | None:
    return None


def shared_dir_env(prefix: str, name: str) -> str:
    """The variable that names one shared directory to a process:
    ``<prefix><NAME>``, the name upper-cased with hyphens as underscores."""
    return prefix + name.upper().replace("-", "_")


class AgentProcessScopes:
    def __init__(
        self,
        spec_for: Callable[[str], AgentSpec | None],
        *,
        default_level: str = "conversation",
        files_dir_for: Callable[[str], Path | None] = lambda _agent: None,
        conversation_files_dir_for: Callable[[str, str], Awaitable[Path | None]] = _no_conversation_files,
        files_dir_env: str = "",
        skills_root: Path | None = None,
        scratch_root: Path | None = None,
        unconfined_by_default: frozenset[str] = frozenset(),
        network_ports: Sequence[int] = (),
        shared_root: Path | None = None,
        shared_dir_env_prefix: str = "",
    ) -> None:
        # Read on every spawn, so a reloaded profile's level and paths apply
        # to the next process.
        self._spec_for = spec_for
        self._default_level: ConfinementLevel = check_confinement_level(default_level)
        # The agent's files directory, and one conversation's (by the runtime
        # session id the process is started under) — the application knows
        # where both are. A variable named ``files_dir_env`` tells the process
        # which one it was given.
        self._files_dir_for = files_dir_for
        self._conversation_files_dir_for = conversation_files_dir_for
        self._files_dir_env = files_dir_env
        self._skills_root = skills_root
        self._scratch_root = scratch_root or Path(tempfile.gettempdir()) / "agent-scratch"
        # Agents that are part of the application rather than its users' (an
        # operator's assistant that reads the application's own configuration):
        # off unless their profile says otherwise.
        self._unconfined_by_default = unconfined_by_default
        # TCP ports every confined process may connect to; an agent's profile
        # adds its own. Empty = the network is not restricted for anyone.
        self._network_ports = tuple(network_ports)
        # Where the directories agents share live, one per name; and the
        # prefix of the variable that names each to the process
        # (``shared_dir_env``). None = no agent shares a directory.
        # Resolved: the path is handed to a process whose working directory
        # is not this one, and a rule names it to the kernel the same way.
        self._shared_root = shared_root.resolve() if shared_root is not None else None
        self._shared_dir_env_prefix = shared_dir_env_prefix
        # Scratch directories handed to processes that have not ended, with
        # how many hold each (a conversation's next process may start before
        # the last one is reported gone).
        self._in_use: dict[Path, int] = {}

    def level_for(self, agent: str) -> ConfinementLevel:
        spec = self._spec_for(agent)
        if spec is not None and spec.confinement is not None:
            return check_confinement_level(spec.confinement)
        if agent in self._unconfined_by_default:
            return "off"
        return self._default_level

    async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope | None:
        level = self.level_for(agent)
        if level == "off":
            return None
        spec = self._spec_for(agent)
        if spec is None:
            # Confined without its own scope it would start with none of what
            # its profile grants (paths, ports): refused, by name, rather than
            # run half-confined and fail somewhere in its turn.
            logger.error("confinement: no profile known for agent %r, so its process is not started", agent)
            raise AgentUnavailable(
                f"agent {agent!r} has no profile: it was removed or renamed, or its agent.yaml no "
                "longer loads; fix the profile and reload the profiles"
            )
        scratch = self._scratch_for(agent, session_id, level)
        tmp, home = private_dir(scratch / "tmp"), private_dir(scratch / "home")
        readable: list[Path] = []
        writable: list[Path] = [tmp, home]
        if cwd:
            # The turn's own directory — a step of a process: the one place it
            # may write besides its scratch, as its caller set it aside.
            writable.append(Path(cwd).expanduser().resolve())
        env = {"TMPDIR": str(tmp), "HOME": str(home)}
        ports: list[int] = list(self._network_ports)
        # What the profile names is on this machine for a process with a
        # network of its own, whether or not the deployment restricts ports.
        own_ports: tuple[int, ...] = tuple(spec.network_ports) if spec is not None else ()
        if spec is not None:
            readable.append(spec.profile_dir)
            readable += spec.confinement_readable
            writable += spec.confinement_writable
            if ports:
                ports += [p for p in spec.network_ports if p not in ports]
            if self._shared_root is not None:
                for name in spec.shared_dirs:
                    shared = private_dir(self._shared_root / name)
                    writable.append(shared)
                    if self._shared_dir_env_prefix:
                        env[shared_dir_env(self._shared_dir_env_prefix, name)] = str(shared)
        if self._skills_root is not None:
            readable.append(self._skills_root)
        files_dir = await self._files_dir(agent, session_id, level)
        if files_dir is not None:
            writable.append(files_dir)
        if self._files_dir_env:
            # Never the agent's directory for a process that may not write it:
            # a skill told to put a file there would fail on every call.
            env[self._files_dir_env] = str(files_dir or tmp)
        # Held last, once nothing above can fail: a scope that never reached
        # its caller is never released, and would keep its scratch for good.
        if level != "agent":
            self._in_use[scratch] = self._in_use.get(scratch, 0) + 1
        return ProcessScope(
            readable=tuple(readable), writable=tuple(writable), tcp_ports=tuple(ports), env=env,
            loopback_ports=own_ports,
        )

    async def _files_dir(self, agent: str, session_id: str | None, level: ConfinementLevel) -> Path | None:
        if level == "agent":
            return self._files_dir_for(agent)
        if session_id is None:
            return None
        found = await self._conversation_files_dir_for(agent, session_id)
        return private_dir(found) if found is not None else None

    def release(self, agent: str, scope: ProcessScope) -> None:
        """The process is gone: a memoryless run's scratch goes with it, a
        conversation's is kept a day from now, and whatever of this agent's
        has been idle longer than that goes."""
        tmp = scope.env.get("TMPDIR")
        scratch = Path(tmp).parent if tmp else None
        held = self._in_use.get(scratch, 0) if scratch is not None else 0
        if scratch is None or not held:
            return  # not handed out here, or the agent level's shared space
        if held > 1:
            self._in_use[scratch] = held - 1
            return
        del self._in_use[scratch]
        try:
            if scratch.name.startswith(_RUN_PREFIX):
                shutil.rmtree(scratch, ignore_errors=True)
            else:
                os.utime(scratch)  # the day it is kept starts now
        except OSError:
            pass
        self._clear_stale_scratch(scratch.parent)

    def _scratch_for(self, agent: str, session_id: str | None, level: ConfinementLevel) -> Path:
        agent_scratch = private_dir(self._scratch_root / agent)
        if level == "agent":
            return agent_scratch
        if session_id:
            scratch = private_dir(agent_scratch / session_id)
        else:
            # Left behind if the scope fails before it is handed out: unheld,
            # it goes by age like any other.
            scratch = Path(tempfile.mkdtemp(prefix=_RUN_PREFIX, dir=agent_scratch))
        return scratch

    def _clear_stale_scratch(self, agent_scratch: Path) -> None:
        cutoff = time.time() - _SCRATCH_KEPT_S
        for path in agent_scratch.iterdir():
            try:
                if (
                    path.name not in _AGENT_SCRATCH and path.is_dir() and not path.is_symlink()
                    and path not in self._in_use and path.stat().st_mtime < cutoff
                ):
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue

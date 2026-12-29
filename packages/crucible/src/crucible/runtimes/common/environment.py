# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a runtime process is started with, out of this process's environment.

A child gets what it needs to run without asking — where programs are, who it
runs as, locale and time zone, how to reach the network, which certificates to
trust — and the names the request inherits beside those. Everything else in
the engine's environment, every token it holds, stays here unless a name is
granted: with a host in another container, the difference between "what the
engine holds" and "what it grants" is the engine's entire secret set.
"""

import fnmatch
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

INHERITED_ALWAYS = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP",
    "LANG", "LANGUAGE", "LC_*", "TZ", "TERM", "COLORTERM",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED",
)


def process_environment(
    *,
    env: Mapping[str, str],
    inherit: Iterable[str] = (),
    inherit_all: bool = False,
    env_files: Mapping[str, Path] | None = None,
    also: Iterable[str] = (),
) -> dict[str, str]:
    """The child's environment: the base set, the runtime's own names
    (``also``, globs allowed — a driver names its runtime's family) and the
    names the request inherits, taken from this process's environment; then
    what the request grants (``env``) and the files it is pointed at
    (``env_files``, as paths). The whole environment only for a process that
    is part of the engine (``inherit_all``)."""
    granted = {name: str(path) for name, path in (env_files or {}).items()}
    if inherit_all:
        return {**os.environ, **env, **granted}
    patterns = (*INHERITED_ALWAYS, *also, *inherit)
    inherited = {
        name: value
        for name, value in os.environ.items()
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
    }
    return {**inherited, **env, **granted}

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Servers a test starts for itself: on a port the system picks, so tests
running side by side never meet on one."""

import socket
import ssl

from aiohttp import web

from crucible.server_port import bound_port


def free_port() -> int:
    """A port nothing listens on right now, for an address a test must know
    before its server starts — a URL the server's own constructor takes, or a
    setting the application reads once. The system picks it and the probe
    closes, so something else may take it before the server binds: a narrow
    window, and the reason to build a server with port 0 and read ``.port``
    after ``start()`` wherever the order allows."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def serve_app(
    app: web.Application, *, host: str = "127.0.0.1", ssl_context: ssl.SSLContext | None = None,
) -> tuple[web.AppRunner, int]:
    """Serve a test's own aiohttp application (a fake upstream, a fake broker)
    on a port the system picks: the runner, for the test to clean up, and the
    port it got."""
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, host, 0, ssl_context=ssl_context).start()
    return runner, bound_port(runner, 0)

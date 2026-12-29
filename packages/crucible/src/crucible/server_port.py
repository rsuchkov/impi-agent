# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The port a server the engine started listens on.

A server built with port 0 is given one by the system when it starts — what
a test, or a program that runs the engine beside itself, asks for so two
never collide. Whoever started it then reads the port here.
"""

from aiohttp import web


def bound_port(runner: web.AppRunner | None, configured: int) -> int:
    """The port a started server listens on — what the system chose when it
    was asked for 0 — else the one it was configured with (not started yet)."""
    if runner is not None:
        for address in runner.addresses:
            if isinstance(address, tuple) and len(address) >= 2:
                return int(address[1])
    return configured

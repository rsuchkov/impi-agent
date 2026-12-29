# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Stand-ins for an application's own tests, the ones this library's tests
run on: a chat platform that records what it was told, connected accounts
kept in memory, an MCP server over HTTP and one over stdio, a provider that
issues tokens, servers on ports the system picks.

Nothing here is imported by the library itself. A module that stands in for
an optional part (``slack``) needs that part's extra installed, as the part
does. What stands in for a runtime lives with its driver, in the driver's own
``testing`` module.
"""

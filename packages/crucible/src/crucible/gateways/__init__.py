# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Gateway adapters: the chat platforms (Slack, Mattermost — each library an
extra, ``crucible-kit[slack]`` / ``crucible-kit[mattermost]``) and the engine's own
transports (ws, http, mcp).

Each gateway normalizes its platform events into neutral message/action types and
routes them to the agent runtime. ``GatewayFactory`` builds an agent's client +
gateway from a neutral ``GatewayConfig``; an application resolves that config from
its own settings. Importing this package loads no chat platform's library.
"""

from crucible.gateways.factory import GatewayFactory
from crucible.gateways.handle import (
    GatewayConfig,
    GatewayHandle,
    needs_http_receiver,
)
from crucible.gateways.leased import LEASE_RENEW_S, LEASE_TTL_S, LeasedGateway

__all__ = [
    "LEASE_RENEW_S",
    "LEASE_TTL_S",
    "GatewayConfig",
    "GatewayFactory",
    "GatewayHandle",
    "LeasedGateway",
    "needs_http_receiver",
]

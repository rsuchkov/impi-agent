# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""http adapter — a request/turn API for programs that cannot hold a socket.

A caller posts a message to an agent's conversation and gets a turn id; it
polls the turn's events (tools running, cards to answer, the reply, how it
ended) and answers cards through the same API. One running turn per
conversation, idempotent on the client's message id, resumable after a reload.
See docs/http-gateway.md for the contract.

auth.py    — who the caller is: the CallerAuthenticator port + TokenCallers
turns.py   — the turns in flight (busy, idempotency, retention) + the flow's tracer
client.py  — ChatClient over the journal (one per agent)
hub.py     — the aiohttp server shared by every agent on the gateway
internal.py — the replicas' routes on the hub (a forwarded turn, a forwarded click) and their client
gateway.py — per-agent lifecycle shim (identity + park-until-stop)

turns.py and client.py serve the mcp gateway too (``gateways.mcp``). A turn's
event log is ``gateways.journal``, shared with the ws gateway: a journal is how
any gateway without a platform behind it keeps a turn's words.
"""

from crucible.gateways.http.auth import (
    Caller,
    CallerAuthenticator,
    CallerRefused,
    Refusal,
    TokenCallers,
)
from crucible.gateways.http.client import HttpChatClient
from crucible.gateways.http.gateway import HttpGateway
from crucible.gateways.http.hub import HttpHub, ReadinessProbe
from crucible.gateways.http.internal import ForwardFailed, HubForwarder, InternalRoutes
from crucible.gateways.http.turns import HttpTurns

# No formatting hint: replies carry Markdown as-is; rendering is the client's.
PROMPT_HINT = ""

__all__ = [
    "PROMPT_HINT",
    "Caller",
    "CallerAuthenticator",
    "CallerRefused",
    "ForwardFailed",
    "HttpChatClient",
    "HttpGateway",
    "HttpHub",
    "HttpTurns",
    "HubForwarder",
    "InternalRoutes",
    "ReadinessProbe",
    "Refusal",
    "TokenCallers",
]

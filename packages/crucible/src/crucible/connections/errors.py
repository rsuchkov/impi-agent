# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What can go wrong inside the connections machinery, by kind — the kind
decides what the person is told. The errors a tool meets through the port
(``ConnectionsError``, ``NotConnected``, ``ProviderUnavailable``) are the
port's own and live with it in ``crucible.ports.connections``."""

from crucible.ports.connections import ConnectionsError

# Why a connect that came back was refused.
LINK_EXPIRED = "expired"  # unknown, already used, or past its time
LINK_FOREIGN = "foreign"  # started by somebody else
LINK_DENIED = "denied"  # the person declined at the provider
LINK_REJECTED = "rejected"  # the provider would not exchange the code
ACCOUNT_REFUSED = "account_refused"  # the application's rule refused that account
LINK_FORGED = "forged"  # the credential form came back without the secret the link carries
# The system would not accept the credential the person entered, or the tokens
# the application brought (``Connections.connect_with_tokens``).
CREDENTIAL_REJECTED = "credential_rejected"


class LinkRefused(ConnectionsError):
    """A connect that came back and was refused, with why (``LINK_*``,
    ``ACCOUNT_REFUSED``) and, when known, the provider account it named."""

    def __init__(self, reason: str, *, provider: str = "", account: str = "", detail: str = "") -> None:
        super().__init__(f"connect refused: {reason}" + (f" ({detail})" if detail else ""))
        self.reason = reason
        self.provider = provider
        self.account = account
        self.detail = detail


class ProviderRejected(ConnectionsError):
    """The provider refused a code or a refresh token: the grant is over."""


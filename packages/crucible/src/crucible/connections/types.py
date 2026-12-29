# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The vocabulary of connected accounts the machinery speaks: what a provider
answers with, a connect that finished, a connection ended.

Who someone is at a provider (``ProviderAccount``) and what a tool is handed
(``TokenGrant``, ``AccessToken``) are the tool layer's vocabulary too, and live
in ``crucible.ports.connections``.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from crucible.ports.connections import ProviderAccount


@dataclass(frozen=True)
class OAuthTokens:
    """What a provider's token endpoint answered. ``refresh_token`` "" = it
    issued none (a refresh then keeps the one it had); ``expires_in`` None =
    the access token does not expire."""

    access_token: str = field(repr=False)
    refresh_token: str = field(default="", repr=False)
    expires_in: int | None = None
    scope: str = ""

    def expires_at(self, now: datetime) -> datetime | None:
        return now + timedelta(seconds=self.expires_in) if self.expires_in is not None else None


@dataclass(frozen=True)
class Connected:
    """A connect that finished: whose, where, as whom — and the ``return_to``
    the application gave ``begin``. ``started_by`` is whom ``begin`` started it
    for, which ``owner`` differs from when the application's ``ConnectionOwner``
    named somebody else once the provider had named the account."""

    owner: str
    provider: str
    account: ProviderAccount
    return_to: str = ""
    started_by: str = ""
    # A sign-in (``begin(sign_in=True)``): the account is the whole answer,
    # nothing was stored, and the callback hands it to whoever asked for the
    # sign-in rather than to the connected page.
    sign_in: bool = False


@dataclass(frozen=True)
class Issued:
    """What a system issued for a credential the person entered, or in
    renewal of one (``RenewingCredentialProvider``): the secret tools act
    with, what renews it (``keep``, "" when nothing does — the secret is
    final), and how long the secret lasts (``expires_in`` seconds; None = it
    does not expire). Kept as an OAuth grant is: the secret and ``keep``
    sealed, the end in the clear."""

    secret: str = field(repr=False)
    keep: str = field(default="", repr=False)
    expires_in: int | None = None

    def tokens(self) -> OAuthTokens:
        return OAuthTokens(access_token=self.secret, refresh_token=self.keep, expires_in=self.expires_in)


@dataclass(frozen=True)
class Ended:
    """A connection that ended, for ``Connections(on_ended=)``: whose, where,
    as whom it was shown, and why (``REASON_*`` in ``crucible.ports.connections``):
    the provider refused to renew it, a call with it came back 401, the person
    or the application ended it, the keys no longer open it."""

    owner: str
    provider: str
    account: ProviderAccount
    reason: str


@dataclass(frozen=True)
class ConnectedAccount:
    """One connection as the application lists them by provider: whose, as
    whom, since when (None for a record from before the moment was kept)."""

    owner: str
    account: ProviderAccount
    connected_at: datetime | None


@dataclass(frozen=True)
class Disconnection:
    """A connection ended. ``revoked`` False = the provider did not confirm the
    revoke, and the person should revoke the application there themselves.
    ``revocable`` False = there was nothing to revoke: a credential the
    person entered is theirs and goes on working at the system until they
    end it there (``revoked`` is False then too)."""

    account: ProviderAccount
    revoked: bool
    revocable: bool = True


@dataclass(frozen=True)
class CredentialForm:
    """The form that asks a person for a credential, as the application
    draws it: which provider, whom the link was made for (``owner``, the
    chat's id of the person — the form names them, so a person handed
    somebody else's link sees it is not theirs), the provider's word on where
    a credential comes from, where the form posts to, the secret the form
    carries back (``csrf``: a post without it did not come from a form the
    engine drew, and spends the link), and what to tell a person who should
    start over."""

    provider: str
    hint: str
    post_url: str
    csrf: str
    owner: str = ""
    start_again: str = ""

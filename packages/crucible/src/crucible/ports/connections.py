# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a tool sees of a person's connected accounts: the account, a token to
call with, and the port that hands them out — nothing about whose they are or
where they came from.

The vocabulary and the port only, so the tool layer depends on this and not on
the machinery behind it (``crucible.connections``, which needs the store).
Values a tool must never repeat — an access token — travel as ``AccessToken``,
which shows nothing of itself in a log line, a traceback or a pickle.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol

from crucible.ports.delegation import ON_BEHALF_OF_DIRECT_ATTRIBUTE
from crucible.ports.turn import ONE_PERSONS_ATTRIBUTE, TurnScope


class ConnectionsError(Exception):
    """Base for every failure of a connected account."""


# Why a person has no usable connection to a provider (``NotConnected.reason``,
# ``Ended.reason``): never had one; the provider refused to renew it; it ran
# out with nothing to renew it with; a call made with it came back 401 and the
# tool forgot it; the person or the application ended it; it could not be
# opened with the keys the engine has.
REASON_NEVER = "never"
REASON_REJECTED = "rejected"
REASON_EXPIRED = "expired"
REASON_FORGOTTEN = "forgotten"
REASON_DISCONNECTED = "disconnected"
REASON_UNREADABLE = "unreadable"


class NotConnected(ConnectionsError):
    """The person has no usable connection to the provider — never had one, or
    it ended (``reason``: refused at renewal, forgotten after a 401,
    disconnected, unreadable with the key). The reason is the one known at the
    moment of raising: a connection that ended earlier reads ``never`` later,
    since nothing of it is kept; the application hears of the ending itself
    through ``Connections(on_ended=)``."""

    def __init__(self, owner: str, provider: str, *, reason: str = REASON_NEVER) -> None:
        super().__init__(f"{owner} is not connected to {provider}")
        self.owner = owner
        self.provider = provider
        self.reason = reason


class ProviderUnavailable(ConnectionsError):
    """The provider could not be asked, or did not answer as it should: try later."""


class AccessToken:
    """A provider's access token, for one call. ``reveal()`` is the only way to
    the value: ``repr``, ``str`` and pickling give nothing away."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "AccessToken(***)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("an access token cannot be pickled")


@dataclass(frozen=True)
class ProviderAccount:
    """Who the person is at the provider. ``extra`` is what else the provider
    said of them that the application asked to keep (``account_extra`` in the
    provider's configuration) — a list of groups, a department — by the
    provider's own field names, as JSON values (what a userinfo answer
    carries: strings, numbers, lists, objects); as of the connect, so a
    reconnect is what refreshes it."""

    id: str
    username: str
    name: str = ""
    email: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TokenGrant:
    """What a tool reads with: the token, whose it is, and which credential it
    was — ``forget`` takes it back to end exactly that one after a 401."""

    provider: str
    token: AccessToken
    account: ProviderAccount
    connect_id: str
    version: int


class ConnectionAccess(Protocol):
    """One person's connected accounts. ``grant`` raises ``NotConnected`` when
    there is no usable connection to that provider — the tool tells the model,
    and the model tells the person how to connect; it never sees a token or a
    connect link."""

    @property
    def providers(self) -> tuple[str, ...]:
        """The providers the person could connect to, connected or not."""
        ...

    async def grant(self, provider: str) -> TokenGrant: ...

    async def forget(self, grant: TokenGrant) -> None:
        """The provider answered a call made with ``grant`` with 401."""
        ...

    async def account(self, provider: str) -> ProviderAccount | None: ...


# The flag a tool's turn is left when the person has no account at a provider
# the tool wanted (``NotConnected`` out of ``grant``): ``connection_wanted:``
# and the provider's name. The flow posts no notice for it; an application
# reads it after the turn (``AgentFlow(after_turn=)``) and puts a "Connect"
# button under the answer, by the fact rather than by the model's words.
CONNECTION_WANTED_FLAG = "connection_wanted:"


def connection_wanted(provider: str) -> str:
    return f"{CONNECTION_WANTED_FLAG}{provider}"


def wanted_connections(flags: Collection[str]) -> tuple[str, ...]:
    """The providers a turn's flags say the person had no account at, in order."""
    return tuple(sorted(f[len(CONNECTION_WANTED_FLAG):] for f in flags if f.startswith(CONNECTION_WANTED_FLAG)))


# (agent, the user the turn acts for, the gateway the conversation is on, the
# turn's scope) -> that person's connections, or None when the turn acts for
# nobody the application can name. The gateway is the conversation's, not the
# agent's default: a program that asserts its users' ids may reach an agent
# that also lives on a chat platform, and those ids are nobody's there.
ConnectionAccessFactory = Callable[[str, str, str, TurnScope | None], ConnectionAccess | None]


def acts_for_one_person(scope: TurnScope | None, *, direct: bool) -> bool:
    """Whether a tool that acts with the person's connected account may: the
    conversation is a direct message, or one person's own by its keying
    (``ONE_PERSONS_ATTRIBUTE``), or the turn is a task's whose asker's
    conversation was (``on_behalf_of_direct``). Where several people share the
    conversation, whom a tool would act as is not settled, and it does not."""
    if direct:
        return True
    if scope is None:
        return False
    return scope.attributes.get(ONE_PERSONS_ATTRIBUTE) == "1" or scope.attributes.get(ON_BEHALF_OF_DIRECT_ATTRIBUTE) == "1"

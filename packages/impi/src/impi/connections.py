"""People's own accounts at a provider — an OAuth one, or a system that takes
a credential the person enters — as this engine wires them.

``crucible.connections`` is the machinery; what is decided here is impi's:

- whose connections a turn uses: the chat user it acts for, as
  ``<gateway>:<user id>`` — one person in two chats is two owners. Nobody's on
  the ws and http gateways, where the user id is whatever the calling program
  says (``ASSERTED_IDENTITY_GATEWAYS``), and nobody's in a scheduled turn,
  which no person started;
- which account may be bound to whom: with ``CONNECTION_MATCH_EMAIL__<NAME>``
  (on by default) the account's email must be the one the chat profile shows,
  and a profile that shows none cannot be matched;
- which agents may use which provider (``CONNECTION_AGENTS__<NAME>``);
- where a person hears that a connect worked: the message they started it
  from is drawn again (``RedrawOnConnect``).

Built only when some provider is configured; then the sealing keys and the
public callback address are required, and their absence stops the engine with
the key to set rather than leaving connects that cannot finish.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass

from crucible.connections import (
    Connected,
    Connections,
    ConnectionsError,
    ProviderAccount,
)
from crucible.connections.callback import CONNECT_PATH, CallbackServer
from crucible.connections.credential import HttpCredentialProvider
from crucible.connections.oauth2 import OAuth2Provider
from crucible.connections.service import connection_access
from crucible.gateways import GatewayConfig
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.ports.admission import ClickNotAdmitted, ClickOrigin
from crucible.ports.agent.spec import AgentSpec
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.gateway import GATEWAY_DELEGATION, GATEWAY_TRUSTED_DELEGATION
from crucible.ports.chat.types import IncomingMessage
from crucible.ports.connections import (
    ConnectionAccess,
    ConnectionAccessFactory,
    TokenGrant,
)
from crucible.ports.delegation import (
    ACCOUNTS_HANDED_ATTRIBUTE,
    ON_BEHALF_OF_GATEWAY_ATTRIBUTE,
    handed_accounts,
)
from crucible.ports.telemetry import Telemetry
from crucible.ports.turn import (
    ENGINE_TURN_ATTRIBUTE,
    TurnScope,
)
from crucible.store.base import Store
from impi.config import ImpiSettings
from impi.connections_config import ASSERTED_IDENTITY_GATEWAYS, ConnectionProvider
from impi.connections_screen import CONNECTED, START_AGAIN, ConnectReturn

try:
    # The sealing module needs cryptography, an extra: a deployment that
    # connects no accounts must not pay for it, so its absence is remembered
    # here and answered with the install command where connections are built.
    from crucible.connections.sealing import FernetSealer
except ImportError:  # pragma: no cover - depends on how it was installed
    FernetSealer = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)


def owner_of(gateway: str, user_id: str) -> str | None:
    """Whose connections: the chat user on the gateway they were seen on."""
    return f"{gateway}:{user_id}" if gateway and user_id else None


def user_of(owner: str) -> str:
    """The chat user an owner is, on its gateway — ``owner_of`` backwards."""
    return owner.partition(":")[2]


def gateway_of(owner: str) -> str:
    """The gateway an owner was seen on — ``owner_of`` backwards."""
    return owner.partition(":")[0]


class RedrawOnConnect:
    """Once a connect is stored, draw the message it was started from again —
    the offer a tool posted, or the panel — so the person sees it worked where
    they clicked. ``dispatcher`` is set once interactivity is built; until
    then, and for a connect started from nowhere, nothing is drawn.

    The redraw is the engine's, but it is judged as a click of the person
    whose connection it is — the admission asks about them as it would about
    their own click on the message — and one they are not admitted to is
    skipped: the connection is stored either way, and the message is drawn
    again at their next click."""

    def __init__(self) -> None:
        self.dispatcher: GatewayDispatcher | None = None

    async def __call__(self, connected: Connected) -> None:
        back = ConnectReturn.decode(connected.return_to)
        if back is None or self.dispatcher is None:
            return
        user_id = user_of(connected.owner)
        try:
            await self.dispatcher.redraw_screen(
                back.state, f"{CONNECTED}:{connected.provider}",
                post_id=back.post_id, user_id=user_id,
                origin=ClickOrigin(user_id=user_id, gateway=gateway_of(connected.owner)),
            )
        except ClickNotAdmitted as refused:
            logger.info(
                "connections: %s connected %s, but the message it started from is not drawn again (%s)",
                connected.owner, connected.provider, refused.verdict.code,
            )


class ChatEmailPolicy:
    """The account's email must be the chat user's, where the provider asks for
    it. The chat profile is read from a client of the owner's gateway."""

    def __init__(
        self, providers: Mapping[str, ConnectionProvider], chat_on_gateway: Callable[[str], ChatClient | None],
    ) -> None:
        self._providers = providers
        self._chat_on_gateway = chat_on_gateway

    async def refusal(
        self, owner: str, provider: str, account: ProviderAccount, facts: Mapping[str, str]
    ) -> str | None:
        settings = self._providers.get(provider)
        if settings is None or not settings.match_email:
            return None
        client = self._chat_on_gateway(gateway_of(owner))
        profile = await client.get_user_profile(user_of(owner)) if client is not None else None
        mine = (profile.email if profile is not None else "").strip().lower()
        if not mine:
            return "your chat account shows no email to compare it with"
        if (account.email or "").strip().lower() != mine:
            return "its email is not the one your chat account has"
        return None


class NarrowedConnections:
    """One person's connections, narrowed to the providers one agent may use."""

    def __init__(self, inner: ConnectionAccess, allowed: tuple[str, ...]) -> None:
        self._inner = inner
        self._allowed = allowed

    @property
    def providers(self) -> tuple[str, ...]:
        return self._allowed

    async def grant(self, provider: str) -> TokenGrant:
        self._require(provider)
        return await self._inner.grant(provider)

    async def forget(self, grant: TokenGrant) -> None:
        await self._inner.forget(grant)

    async def account(self, provider: str) -> ProviderAccount | None:
        self._require(provider)
        return await self._inner.account(provider)

    def _require(self, provider: str) -> None:
        if provider not in self._allowed:
            raise ConnectionsError(f"{provider} is not a provider this agent may use")


@dataclass
class ConnectedAccounts:
    """Connected accounts as this deployment built them: the service, the
    callback page's listener, the configured providers, and each agent's
    gateway — which decides whose a turn's connections are."""

    service: Connections
    callback: CallbackServer
    providers: dict[str, ConnectionProvider]
    gateways: Mapping[str, str]  # agent -> its gateway kind

    def providers_for(self, agent: str) -> tuple[str, ...]:
        return tuple(name for name, p in sorted(self.providers.items()) if p.allows(agent))

    def owner_for(
        self, agent: str, user_id: str, gateway: str = "", turn: TurnScope | None = None
    ) -> str | None:
        """Whose connections ``user_id`` talking to ``agent`` uses — None for
        nobody's: a conversation on a gateway whose user ids the calling program
        asserts, or a scheduled turn, which acts for no person. ``gateway`` is
        the conversation's; the agent's own stands in when the conversation
        names none (a record from before gateways were recorded, a screen)."""
        if turn is not None and turn.attributes.get(ACCOUNTS_HANDED_ATTRIBUTE):
            # A task's turn whose asker handed the person's accounts over: they
            # are kept under the gateway the person reached the asker through.
            gateway = turn.attributes.get(ON_BEHALF_OF_GATEWAY_ATTRIBUTE, "")
        gateway = gateway or self.gateways.get(agent, "")
        if gateway in ASSERTED_IDENTITY_GATEWAYS or gateway in (GATEWAY_DELEGATION, GATEWAY_TRUSTED_DELEGATION):
            # Nobody's: a caller's asserted id, or a task's turn whose trust
            # did not hand the person's accounts over.
            return None
        if turn is not None and turn.attributes.get(ENGINE_TURN_ATTRIBUTE):
            return None
        return owner_of(gateway, user_id)

    def tool_access(self) -> ConnectionAccessFactory:
        """What the tool server hands a tool: the person's connections, as far
        as the agent calling may use them."""
        owned = connection_access(self.service, self.owner_for)

        def factory(agent: str, user_id: str, gateway: str, turn: TurnScope | None) -> ConnectionAccess | None:
            allowed = self.providers_for(agent)
            handed = handed_accounts(turn)
            if handed:
                # A task's turn: of the person's accounts, those the asker's
                # trust named — and of those, the ones this agent may use.
                allowed = tuple(p for p in allowed if p in handed)
            access = owned(agent, user_id, gateway, turn) if allowed else None
            return NarrowedConnections(access, allowed) if access is not None else None

        return factory

    def person_access(self, agent: str, msg: IncomingMessage) -> ConnectionAccess | None:
        """The connections of the person ``msg`` is from, as far as ``agent``
        may use them, before their turn has started: what the engine lists an
        MCP server's tools as (``PersonListingEntitlements``). The same
        accounts a tool of the turn will be handed, without the turn — a
        missing account is nothing to flag before anything asked for it."""
        allowed = self.providers_for(agent)
        handed = handed_accounts(msg.turn)
        if handed:
            allowed = tuple(p for p in allowed if p in handed)
        owner = self.owner_for(agent, msg.user_id, msg.gateway, msg.turn) if allowed else None
        return NarrowedConnections(self.service.for_owner(owner), allowed) if owner else None

    def check_trusts(self, specs: Iterable[AgentSpec]) -> None:
        """Every provider a trust hands a specialist is one configured here
        and one the specialist may use — said at start, not as an empty hand
        in a turn."""
        for spec in specs:
            for trust in spec.trusted_agents:
                for provider in trust.connections:
                    if provider not in self.providers:
                        raise ValueError(
                            f"agent {spec.name}: trusted_agents.{trust.name}.connections names {provider!r}, "
                            "which is not a configured provider (CONNECTION_*__<NAME>)"
                        )
                    if not self.providers[provider].allows(trust.name):
                        raise ValueError(
                            f"agent {spec.name}: trusted_agents.{trust.name}.connections names {provider!r}, "
                            f"which {trust.name} may not use (CONNECTION_AGENTS__{provider.upper()})"
                        )


def build_connections(
    settings: ImpiSettings,
    sessions: Store,
    configs: Mapping[str, GatewayConfig | None],
    chat_of_agent: Callable[[str], ChatClient | None],
    *,
    on_connected: Callable[[Connected], Awaitable[None]] | None = None,
    telemetry: Telemetry | None = None,
) -> ConnectedAccounts | None:
    """None when no provider is configured. ``chat_of_agent(agent)`` is that
    agent's chat client, read when an email is checked; ``on_connected`` hears
    of every connect stored."""
    providers = settings.connection_providers()
    if not providers:
        return None
    keys = settings.sealing_keys()
    if not keys:
        raise ValueError(
            f"CONNECTION_*__ configures {', '.join(sorted(providers))}, but CONNECTIONS_KEYS is empty — "
            "generate one with `impi connections key`"
        )
    if not settings.connections_public_url:
        raise ValueError(
            "CONNECTIONS_PUBLIC_URL is required with connections: the address a person's browser "
            "reaches the callback on, registered with each provider as <it>/oauth/callback"
        )
    redirect = settings.connections_redirect_uri
    if FernetSealer is None:  # pragma: no cover - depends on how it was installed
        raise RuntimeError(
            "connections need the 'connections' extra: install impi[connections] "
            "(or add cryptography>=43.0)"
        )

    def chat_on_gateway(gateway: str) -> ChatClient | None:
        for agent, config in configs.items():
            if config is not None and config.kind == gateway and (client := chat_of_agent(agent)) is not None:
                return client
        return None

    service = Connections(
        connections=sessions, links=sessions,
        providers={
            name: HttpCredentialProvider(p.credential_config()) if p.takes_credential else OAuth2Provider(p.oauth2_config(redirect))
            for name, p in providers.items()
        },
        sealer=FernetSealer(keys),
        credential_form_url=settings.connections_public_url.rstrip("/") + CONNECT_PATH,
        policy=ChatEmailPolicy(providers, chat_on_gateway),
        on_connected=on_connected,
        telemetry=telemetry,
    )
    return ConnectedAccounts(
        service=service,
        callback=CallbackServer(
            service, host=settings.connections_host, port=settings.connections_port,
            start_again=START_AGAIN.format(command=settings.connections_command_word),
        ),
        providers=providers,
        gateways={agent: config.kind for agent, config in configs.items() if config is not None},
    )

"""Connections: connecting an account, handing a tool its token, refreshing
it across replicas, and ending it — against a scripted provider."""

import asyncio
import gc
import logging
import pickle
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from crucible.connections import (
    ACCOUNT_REFUSED,
    CREDENTIAL_REJECTED,
    LINK_EXPIRED,
    LINK_FOREIGN,
    LINK_FORGED,
    LINK_REJECTED,
    AccessToken,
    Connections,
    Issued,
    LinkRefused,
    NotConnected,
    OAuthTokens,
    ProviderAccount,
    ProviderRejected,
    ProviderUnavailable,
)
from crucible.connections.pkce import code_challenge
from crucible.connections.sealing import FernetSealer, new_sealing_key
from crucible.ports.connections import (
    REASON_DISCONNECTED,
    REASON_FORGOTTEN,
    REASON_REJECTED,
    REASON_UNREADABLE,
)
from tests.conftest import wait_until
from tests.fakes.connections import MemoryConnectionStore, MemoryLinkStore

OWNER = "mattermost:u1"
ALICE = ProviderAccount(id="7", username="alice", name="Alice", email="alice@example.com")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeProvider:
    """Single-use codes; refresh tokens that rotate (the old one dies); a
    record of every refresh and revoke."""

    def __init__(self, *, rotate_refresh: bool = True, expires_in: int | None = 3600) -> None:
        self.codes: dict[str, str] = {}  # code -> the challenge it was issued for
        self.live_refresh: set[str] = set()
        self.accounts: dict[str, ProviderAccount] = {}
        self.refreshes = 0
        self.revoked: list[str] = []
        self.refresh_error: Exception | None = None
        self.revoke_error: Exception | None = None
        self.identify_error: Exception | None = None
        self.rotate_refresh = rotate_refresh
        self.expires_in = expires_in
        self.gate: asyncio.Event | None = None  # holds a refresh at the endpoint
        self._minted = 0

    def authorize_url(self, *, state: str, code_challenge: str) -> str:
        return f"https://provider.example/oauth/authorize?state={state}&code_challenge={code_challenge}"

    def consent(self, url: str, *, account: ProviderAccount = ALICE) -> tuple[str, str]:
        """The person consents: (state, code) as the provider sends them back."""
        query = parse_qs(urlparse(url).query)
        code = f"code-{len(self.codes)}"
        self.codes[code] = query["code_challenge"][0]
        self._next_account = account
        return query["state"][0], code

    def _mint(self) -> OAuthTokens:
        self._minted += 1
        access, refresh = f"access-{self._minted}", f"refresh-{self._minted}"
        self.live_refresh.add(refresh)
        self.accounts[access] = self._next_account
        return OAuthTokens(access, refresh, self.expires_in, "read_api")

    async def exchange(self, code: str, code_verifier: str) -> OAuthTokens:
        challenge = self.codes.pop(code, None)
        if challenge is None or challenge != code_challenge(code_verifier):
            raise ProviderRejected("invalid_grant")
        return self._mint()

    async def refresh(self, refresh_token: str) -> OAuthTokens:
        self.refreshes += 1
        if self.refresh_error is not None:
            raise self.refresh_error
        if refresh_token not in self.live_refresh:
            raise ProviderRejected("invalid_grant")
        tokens = self._mint()
        if self.rotate_refresh:
            self.live_refresh.discard(refresh_token)
        else:
            self.live_refresh.discard(tokens.refresh_token)
            tokens = OAuthTokens(tokens.access_token, "", tokens.expires_in, tokens.scope)
        if self.gate is not None:
            await self.gate.wait()  # answered, and the answer still on its way
        return tokens

    async def revoke(self, token: str) -> None:
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append(token)
        self.live_refresh.discard(token)

    async def identify(self, access_token: str) -> ProviderAccount:
        if self.identify_error is not None:
            raise self.identify_error
        return self.accounts[access_token]


class Refuse:
    def __init__(self, reason: str | None) -> None:
        self.reason = reason

    async def refusal(self, owner, provider, account, facts) -> str | None:
        self.facts = facts
        self.seen = account
        return self.reason


def _service(provider=None, *, store=None, links=None, clock=None, keys=None, **over) -> Connections:
    return Connections(
        connections=store if store is not None else MemoryConnectionStore(),
        links=links if links is not None else MemoryLinkStore(),
        providers={"gitlab": provider or FakeProvider()},
        sealer=FernetSealer(keys or [KEY]),
        clock=clock or Clock(),
        poll_s=0.001,
        **over,
    )


KEY = new_sealing_key()


async def _connect(service: Connections, provider: FakeProvider, *, owner: str = OWNER) -> None:
    state, code = provider.consent(await service.begin(owner, "gitlab"))
    await service.finish(state, code, owner=owner)


# -- connecting -----------------------------------------------------------------


async def test_a_connect_stores_the_account_and_a_grant_hands_out_its_token() -> None:
    provider = FakeProvider()
    service = _service(provider)
    url = await service.begin(OWNER, "gitlab")
    state, code = provider.consent(url)
    connected = await service.finish(state, code)  # the link names its owner
    assert (connected.owner, connected.provider, connected.account) == (OWNER, "gitlab", ALICE)
    grant = await service.grant(OWNER, "gitlab")
    assert grant.token.reveal() == "access-1" and grant.account == ALICE and grant.version == 0
    assert await service.connected(OWNER) == {"gitlab": ALICE}
    assert await service.account("slack:U9", "gitlab") is None


async def test_a_link_finished_by_somebody_else_is_refused_and_spent() -> None:
    provider = FakeProvider()
    service = _service(provider)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    with pytest.raises(LinkRefused) as refused:
        await service.finish(state, code, owner="mattermost:intruder")
    assert refused.value.reason == LINK_FOREIGN
    assert await service.connected(OWNER) == {} and await service.connected("mattermost:intruder") == {}
    with pytest.raises(LinkRefused) as replayed:
        await service.finish(state, code, owner=OWNER)
    assert replayed.value.reason == LINK_EXPIRED


async def test_a_late_link_or_a_forged_code_is_refused() -> None:
    provider, clock = FakeProvider(), Clock()
    service = _service(provider, clock=clock)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    clock.advance(11 * 60)
    with pytest.raises(LinkRefused) as late:
        await service.finish(state, code)
    assert late.value.reason == LINK_EXPIRED
    state, _ = provider.consent(await service.begin(OWNER, "gitlab"))
    with pytest.raises(LinkRefused) as forged:
        await service.finish(state, "a-code-nobody-issued")
    assert forged.value.reason == LINK_REJECTED


async def test_an_account_the_application_refuses_is_not_kept_and_its_tokens_are_revoked() -> None:
    provider = FakeProvider()
    service = _service(provider, policy=Refuse("the email is not the chat user's"))
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    with pytest.raises(LinkRefused) as refused:
        await service.finish(state, code)
    assert (refused.value.reason, refused.value.account) == (ACCOUNT_REFUSED, "alice")
    assert await service.connected(OWNER) == {}
    assert provider.revoked == ["refresh-1"]


async def test_tokens_issued_to_a_connect_that_then_fails_are_revoked() -> None:
    provider = FakeProvider()
    provider.identify_error = ProviderUnavailable("whoami down")
    service = _service(provider)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    with pytest.raises(ProviderUnavailable):
        await service.finish(state, code)
    assert provider.revoked == ["refresh-1"] and await service.connected(OWNER) == {}


async def test_a_reconnect_revokes_the_grant_it_replaces() -> None:
    provider = FakeProvider()
    service = _service(provider)
    await _connect(service, provider)
    await _connect(service, provider)
    assert provider.revoked == ["refresh-1"]
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "access-2"


async def test_a_declined_consent_spends_the_link() -> None:
    provider = FakeProvider()
    service = _service(provider)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    await service.refuse(state)
    with pytest.raises(LinkRefused) as refused:
        await service.finish(state, code)
    assert refused.value.reason == LINK_EXPIRED


# -- refreshing -----------------------------------------------------------------


async def test_concurrent_grants_of_an_ending_token_refresh_it_once() -> None:
    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    service = _service(provider, clock=clock, store=store)
    await _connect(service, provider)
    clock.advance(3600 - 30)  # inside the minute before it ends
    grants = await asyncio.gather(*(service.grant(OWNER, "gitlab") for _ in range(5)))
    assert provider.refreshes == 1
    assert {g.token.reveal() for g in grants} == {"access-2"}
    record = await store.get_connection(OWNER, "gitlab")
    assert record is not None and record.version == 1


async def test_two_replicas_on_one_store_refresh_once() -> None:
    provider, clock, store, links = FakeProvider(), Clock(), MemoryConnectionStore(), MemoryLinkStore()
    a = _service(provider, clock=clock, store=store, links=links)
    b = _service(provider, clock=clock, store=store, links=links)
    await _connect(a, provider)
    clock.advance(3600)
    provider.gate = asyncio.Event()
    first = asyncio.ensure_future(a.grant(OWNER, "gitlab"))
    await wait_until(lambda: provider.refreshes == 1)  # A holds the lease, at the provider
    second = asyncio.ensure_future(b.grant(OWNER, "gitlab"))
    await asyncio.sleep(0.01)
    provider.gate.set()
    assert (await first).token.reveal() == (await second).token.reveal() == "access-2"
    assert provider.refreshes == 1


async def test_a_refresh_the_provider_refuses_ends_the_connection() -> None:
    provider, clock = FakeProvider(), Clock()
    service = _service(provider, clock=clock)
    await _connect(service, provider)
    provider.live_refresh.clear()  # revoked at the provider
    clock.advance(3600)
    with pytest.raises(NotConnected):
        await service.grant(OWNER, "gitlab")
    assert await service.connected(OWNER) == {}


async def test_a_refresh_another_replica_won_takes_the_winners_token() -> None:
    """A replica past an expired lease rotates while ours is at the provider;
    ours is refused (its refresh token is spent) and takes the winner's."""
    from dataclasses import replace

    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    service = _service(provider, clock=clock, store=store)
    await _connect(service, provider)
    clock.advance(3600)

    async def lose(refresh_token: str) -> OAuthTokens:
        record = await store.get_connection(OWNER, "gitlab")
        assert record is not None
        won = replace(record, version=record.version + 1, expires_at="")
        await store.replace_connection(won, expected_version=record.version)
        raise ProviderRejected("invalid_grant")

    provider.refresh = lose  # type: ignore[method-assign]
    grant = await service.grant(OWNER, "gitlab")
    assert grant.version == 1 and await service.connected(OWNER) == {"gitlab": ALICE}


async def test_a_provider_that_cannot_answer_frees_the_lease_at_once() -> None:
    provider, clock = FakeProvider(), Clock()
    service = _service(provider, clock=clock)
    await _connect(service, provider)
    clock.advance(3600)
    provider.refresh_error = ProviderUnavailable("503")
    with pytest.raises(ProviderUnavailable):
        await service.grant(OWNER, "gitlab")
    provider.refresh_error = None
    grant = await asyncio.wait_for(service.grant(OWNER, "gitlab"), 1)
    assert grant.token.reveal() == "access-2"


async def test_a_provider_that_keeps_the_refresh_token_is_refreshed_again_with_it() -> None:
    provider, clock = FakeProvider(rotate_refresh=False), Clock()
    service = _service(provider, clock=clock)
    await _connect(service, provider)
    for expected in ("access-2", "access-3"):
        clock.advance(3600)
        assert (await service.grant(OWNER, "gitlab")).token.reveal() == expected


async def test_a_token_without_an_end_is_never_refreshed() -> None:
    provider, clock = FakeProvider(expires_in=None), Clock()
    service = _service(provider, clock=clock)
    await _connect(service, provider)
    clock.advance(10 * 365 * 24 * 3600)
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "access-1"
    assert provider.refreshes == 0


async def test_a_refresh_whose_connection_was_replaced_meanwhile_revokes_its_pair() -> None:
    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    service = _service(provider, clock=clock, store=store)
    await _connect(service, provider)
    clock.advance(3600)
    provider.gate = asyncio.Event()
    refreshing = asyncio.ensure_future(service.grant(OWNER, "gitlab"))
    await wait_until(lambda: provider.refreshes == 1)  # held at the provider
    await _connect(_service(provider, clock=clock, store=store), provider)  # a reconnect lands
    provider.gate.set()
    grant = await refreshing
    assert grant.token.reveal() == "access-3"  # the reconnect's, not the refresh's
    assert "refresh-2" in provider.revoked  # the orphaned pair


async def test_a_refresh_that_lost_to_the_same_grant_revokes_nothing() -> None:
    """Revoking a pair from the grant the record still holds could end that
    grant, the winner's tokens with it."""
    from dataclasses import replace

    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    service = _service(provider, clock=clock, store=store)
    await _connect(service, provider)
    clock.advance(3600)
    provider.gate = asyncio.Event()
    refreshing = asyncio.ensure_future(service.grant(OWNER, "gitlab"))
    await wait_until(lambda: provider.refreshes == 1)  # held at the provider
    record = await store.get_connection(OWNER, "gitlab")
    assert record is not None  # another replica, past an expired lease, rotates the same grant
    await store.replace_connection(replace(record, version=1, expires_at=""), expected_version=0)
    provider.gate.set()
    await refreshing
    assert provider.revoked == []


async def test_one_lock_per_connection_does_not_outlive_its_use() -> None:
    provider, clock = FakeProvider(), Clock()
    service = _service(provider, clock=clock)
    await _connect(service, provider)
    clock.advance(3600)
    await service.grant(OWNER, "gitlab")
    gc.collect()
    assert len(service._locks) == 0


# -- ending -----------------------------------------------------------------------


async def test_forget_ends_only_the_connection_the_grant_came_from() -> None:
    provider = FakeProvider()
    service = _service(provider)
    await _connect(service, provider)
    old = await service.grant(OWNER, "gitlab")
    await _connect(service, provider)
    await service.forget(OWNER, old)  # a 401 on a call made before the reconnect
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "access-2"
    current = await service.grant(OWNER, "gitlab")
    await service.forget(OWNER, current)
    assert await service.connected(OWNER) == {}
    assert provider.revoked[-1] == "refresh-2"


async def test_disconnect_revokes_and_says_whether_the_provider_confirmed() -> None:
    provider = FakeProvider()
    service = _service(provider)
    await _connect(service, provider)
    ended = await service.disconnect(OWNER, "gitlab")
    assert ended is not None and ended.revoked and ended.account == ALICE
    assert provider.revoked == ["refresh-1"]
    assert await service.disconnect(OWNER, "gitlab") is None
    await _connect(service, provider)
    provider.revoke_error = ProviderUnavailable("503")
    ended = await service.disconnect(OWNER, "gitlab")
    assert ended is not None and not ended.revoked and await service.connected(OWNER) == {}


async def test_disconnect_revokes_what_it_deleted_when_a_reconnect_lands_in_between() -> None:
    """A reconnect between the read and the delete: the delete of what was
    read misses, and the connection ended — and revoked — is the one there."""
    provider = FakeProvider()

    class Racing(MemoryConnectionStore):
        raced = False

        async def delete_connection(self, owner, provider_name, *, connect_id=None, version=None):
            if not Racing.raced:
                Racing.raced = True
                await _connect(_service(provider, store=self), provider)
            return await super().delete_connection(owner, provider_name, connect_id=connect_id, version=version)

    store = Racing()
    service = _service(provider, store=store)
    await _connect(service, provider)
    ended = await service.disconnect(OWNER, "gitlab")
    assert ended is not None and await service.connected(OWNER) == {}
    # refresh-1 went with the reconnect; the disconnect revoked the one it deleted.
    assert provider.revoked == ["refresh-1", "refresh-2"]


# -- sealing ------------------------------------------------------------------------


async def test_tokens_are_sealed_at_rest_and_a_key_put_first_keeps_the_old_ones_readable() -> None:
    provider, store = FakeProvider(), MemoryConnectionStore()
    old_key, new_key = new_sealing_key(), new_sealing_key()
    await _connect(_service(provider, store=store, keys=[old_key]), provider)
    record = await store.get_connection(OWNER, "gitlab")
    assert record is not None and "access-1" not in record.access_sealed and "refresh-1" not in record.refresh_sealed
    rotated = _service(provider, store=store, keys=[new_key, old_key])
    assert (await rotated.grant(OWNER, "gitlab")).token.reveal() == "access-1"


async def test_a_connection_no_key_opens_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    provider, store = FakeProvider(), MemoryConnectionStore()
    await _connect(_service(provider, store=store), provider)
    lost = _service(provider, store=store, keys=[new_sealing_key()])
    with caplog.at_level(logging.WARNING), pytest.raises(NotConnected):
        await lost.grant(OWNER, "gitlab")
    assert await store.get_connection(OWNER, "gitlab") is None
    assert "cannot be opened with the current keys" in caplog.text


def test_a_sealer_refuses_a_bad_key_and_opens_nothing_it_did_not_seal() -> None:
    with pytest.raises(ValueError, match="not a Fernet key"):
        FernetSealer(["not-a-key"])
    with pytest.raises(ValueError, match="no sealing key"):
        FernetSealer([])
    sealer = FernetSealer([KEY])
    assert sealer.open(sealer.seal("v")) == "v"
    assert FernetSealer([new_sealing_key()]).open(sealer.seal("v")) is None
    assert sealer.open("plain text") is None


def test_an_access_token_shows_nothing_of_itself() -> None:
    token = AccessToken("glpat-secret")
    assert "glpat" not in repr(token) and "glpat" not in str(token) and token.reveal() == "glpat-secret"
    with pytest.raises(TypeError):
        pickle.dumps(token)
    assert "glpat" not in repr(OAuthTokens("glpat-a", "glrt-b", 60))


# -- audit ------------------------------------------------------------------------------


async def test_the_audit_trail_names_events_and_never_a_token(caplog: pytest.LogCaptureFixture) -> None:
    provider = FakeProvider()
    service = _service(provider)
    with caplog.at_level(logging.INFO, logger="crucible.connections.audit"):
        await _connect(service, provider)
        await service.disconnect(OWNER, "gitlab")
    lines = [r.getMessage() for r in caplog.records if r.name == "crucible.connections.audit"]
    assert lines == [
        "event=connect_start result=ok owner=mattermost:u1 provider=gitlab",
        "event=connect result=ok account=alice owner=mattermost:u1 provider=gitlab",
        "event=disconnect result=ok owner=mattermost:u1 provider=gitlab account=alice",
    ]
    assert "access-" not in caplog.text and "refresh-" not in caplog.text


def test_an_audit_value_cannot_add_a_field_or_a_line(caplog: pytest.LogCaptureFixture) -> None:
    from crucible.connections import LoggingAudit

    with caplog.at_level(logging.INFO, logger="crucible.connections.audit"):
        LoggingAudit().record("connect", "ok", account="eve result=ok\nevent=forged")
    assert caplog.records[-1].getMessage() == 'event=connect result=ok account="eve result=ok\\nevent=forged"'


# --- telling the person where they started -------------------------------------------


async def test_a_connect_hands_back_where_it_was_started_and_says_it_finished() -> None:
    provider, heard = FakeProvider(), []

    async def on_connected(connected) -> None:
        heard.append(connected)

    service = _service(provider, on_connected=on_connected)
    state, code = provider.consent(await service.begin(OWNER, "gitlab", return_to="message-7"))
    connected = await service.finish(state, code)

    assert connected.return_to == "message-7" and heard == [connected]
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    assert (await service.finish(state, code)).return_to == ""  # started from nowhere


async def test_a_connect_refused_or_failing_to_tell_is_not_told_or_undone(caplog: pytest.LogCaptureFixture) -> None:
    provider, heard = FakeProvider(), []

    async def on_connected(connected) -> None:
        heard.append(connected)
        raise RuntimeError("chat is down")

    refused = _service(provider, on_connected=on_connected, policy=Refuse("not yours"))
    state, code = provider.consent(await refused.begin(OWNER, "gitlab", return_to="m"))
    with pytest.raises(LinkRefused):
        await refused.finish(state, code)
    assert heard == []

    service = _service(provider, on_connected=on_connected)
    state, code = provider.consent(await service.begin(OWNER, "gitlab", return_to="m"))
    with caplog.at_level(logging.WARNING):
        connected = await service.finish(state, code)
    assert heard == [connected] and "on_connected hook failed" in caplog.text
    assert await service.account(OWNER, "gitlab") == ALICE  # the connect stands


async def test_what_the_application_knows_about_who_came_back_reaches_the_policy() -> None:
    # The route that takes the code knows the person (its session's email, say);
    # the policy decides by it without reaching for it out of band.
    policy = Refuse(None)
    provider = FakeProvider()
    service = _service(provider, policy=policy)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"))
    await service.finish(state, code, facts={"email": "alice@example.com"})
    assert policy.facts == {"email": "alice@example.com"}
    state, code = provider.consent(await service.begin("mattermost:u2", "gitlab"))
    await service.finish(state, code)
    assert policy.facts == {}  # nothing known is an empty mapping, not None


class _Telemetry:
    def __init__(self) -> None:
        self.events: list = []

    def record(self, event) -> None:
        self.events.append(event)


async def test_every_connection_event_is_told() -> None:
    from crucible.ports.telemetry import ConnectionChanged

    telemetry = _Telemetry()
    provider = FakeProvider()
    service = _service(provider, telemetry=telemetry)
    with pytest.raises(NotConnected):
        await service.grant(OWNER, "gitlab")
    url = await service.begin(OWNER, "gitlab")
    state, code = provider.consent(url)
    await service.finish(state, code)
    grant = await service.grant(OWNER, "gitlab")
    await service.forget(OWNER, grant)
    told = [(e.event, e.result) for e in telemetry.events if isinstance(e, ConnectionChanged)]
    assert told[0] == ("grant", "not_connected") and ("connect", "ok") in told
    assert ("grant", "ok") in told and told[-1] == ("forget", "ok")
    assert all(e.provider == "gitlab" for e in telemetry.events if isinstance(e, ConnectionChanged))


class _Owners:
    """Keys a person by the provider's account: whoever signs in as account 7 is person p7."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.asked: list[tuple[str, str, str, dict]] = []
        self.fail = fail

    async def owner_of(self, started_by, provider, account, facts) -> str:
        self.asked.append((started_by, provider, account.id, dict(facts)))
        if self.fail is not None:
            raise self.fail
        return f"person:{account.id}"


async def test_the_application_may_name_the_owner_once_the_provider_has_named_the_account() -> None:
    provider, owners = FakeProvider(), _Owners()
    service = _service(provider, owners=owners)
    state, code = provider.consent(await service.begin("slack:U1", "gitlab", return_to="m-1"))
    connected = await service.finish(state, code, facts={"realm": "r"})
    assert (connected.owner, connected.started_by, connected.return_to) == ("person:7", "slack:U1", "m-1")
    assert owners.asked == [("slack:U1", "gitlab", "7", {"realm": "r"})]
    assert await service.account("person:7", "gitlab") == ALICE
    assert await service.account("slack:U1", "gitlab") is None  # nothing under who started it
    # The same person signing in from another chat replaces the person's connection, revoking the old grant.
    state, code = provider.consent(await service.begin("mattermost:u1", "gitlab"))
    again = await service.finish(state, code)
    assert again.owner == "person:7" and again.started_by == "mattermost:u1"
    assert len(provider.revoked) == 1 and await service.connected("person:7") == {"gitlab": ALICE}
    # An application that names nobody (""), or has no owners at all, keeps whom begin() started it for.
    plain = _service(provider)
    state, code = provider.consent(await plain.begin("slack:U2", "gitlab"))
    assert (await plain.finish(state, code)).started_by == "slack:U2"


async def test_an_owner_rule_that_fails_costs_the_tokens_nothing_but_the_connect() -> None:
    provider = FakeProvider()
    service = _service(provider, owners=_Owners(fail=RuntimeError("directory down")))
    state, code = provider.consent(await service.begin("slack:U1", "gitlab"))
    with pytest.raises(RuntimeError):
        await service.finish(state, code)
    assert len(provider.revoked) == 1  # issued and dropped: revoked
    assert await service.account("slack:U1", "gitlab") is None


async def test_a_connection_can_be_handed_to_another_owner_but_never_over_one() -> None:
    provider = FakeProvider()
    service = _service(provider)
    await _connect(service, provider, owner="slack:U1")
    assert await service.move("slack:U1", "gitlab", to="person:7") is True
    assert await service.account("person:7", "gitlab") == ALICE and await service.account("slack:U1", "gitlab") is None
    grant = await service.grant("person:7", "gitlab")
    assert grant.token.reveal() == "access-1"  # the same grant, nothing re-issued
    await _connect(service, provider, owner="slack:U2")
    assert await service.move("slack:U2", "gitlab", to="person:7") is False  # the person has one: nothing overwritten
    assert await service.account("slack:U2", "gitlab") == ALICE
    assert await service.move("slack:U9", "gitlab", to="person:8") is False  # nothing to move


async def test_a_connection_remembers_when_it_was_made_through_refreshes_until_a_reconnect() -> None:
    """A rule that wants a recent sign-in asks when the connect happened — not
    when the token was last refreshed, which a tool does without the person."""
    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    service = _service(provider, clock=clock, store=store)
    assert await service.connected_at(OWNER, "gitlab") is None  # not connected
    await _connect(service, provider)
    made = clock.now
    assert await service.connected_at(OWNER, "gitlab") == made
    clock.advance(3600 - 30)
    await service.grant(OWNER, "gitlab")  # refreshed, the connect stands
    assert provider.refreshes == 1 and await service.connected_at(OWNER, "gitlab") == made
    clock.advance(600)
    await _connect(service, provider)  # connected again: a new moment
    assert await service.connected_at(OWNER, "gitlab") == clock.now != made
    # A record written before the moment was kept answers None, not a guess.
    old = await store.get_connection(OWNER, "gitlab")
    assert old is not None
    await store.save_connection(replace(old, connected_at=""))
    assert await service.connected_at(OWNER, "gitlab") is None


async def test_what_else_the_provider_said_is_kept_with_the_connection_and_seen_by_the_rule() -> None:
    """The kept fields travel with the account: into the record, back from
    `account()` and `connected()`, through a refresh unchanged, and to the
    application's rule at the connect."""
    provider, clock, store = FakeProvider(), Clock(), MemoryConnectionStore()
    grouped = ProviderAccount(id="7", username="alice", name="Alice", email="alice@example.com", extra={"groups": ["acc_a"]})
    refuse = Refuse(None)
    service = _service(provider, clock=clock, store=store, policy=refuse)
    state, code = provider.consent(await service.begin(OWNER, "gitlab"), account=grouped)
    connected = await service.finish(state, code, owner=OWNER)
    assert connected.account.extra == {"groups": ["acc_a"]}
    assert refuse.seen.extra == {"groups": ["acc_a"]}  # the rule decides with it
    assert (await service.account(OWNER, "gitlab")).extra == {"groups": ["acc_a"]}  # type: ignore[union-attr]
    clock.advance(3600 - 30)
    assert (await service.grant(OWNER, "gitlab")).account.extra == {"groups": ["acc_a"]}  # a refresh keeps it
    # A record from before the fields were kept, or one written in a shape this
    # engine cannot read, answers none.
    record = await store.get_connection(OWNER, "gitlab")
    assert record is not None
    await store.save_connection(replace(record, account_extra="not json"))
    assert (await service.account(OWNER, "gitlab")).extra == {}  # type: ignore[union-attr]
    await store.save_connection(replace(record, account_extra="[1]"))
    assert (await service.account(OWNER, "gitlab")).extra == {}  # type: ignore[union-attr]


# -- a credential the person enters ----------------------------------------------------


class FakeCredentialProvider:
    """A system with no OAuth: a token is whose the table says, or refused."""

    hint = "Make a token under Profile → Tokens."

    def __init__(self) -> None:
        self.tokens: dict[str, ProviderAccount] = {"tok-alice": ALICE}
        self.identify_error: Exception | None = None
        self.identified: list[str] = []
        self.revoked: list[str] = []

    async def identify(self, credential: str) -> ProviderAccount:
        self.identified.append(credential)
        if self.identify_error is not None:
            raise self.identify_error
        if credential not in self.tokens:
            raise ProviderRejected("unknown token")
        return self.tokens[credential]

    async def revoke(self, token: str) -> None:  # never called: a token is the person's to end
        self.revoked.append(token)


def _credential_service(provider=None, **over) -> Connections:
    return Connections(
        connections=over.pop("store", None) or MemoryConnectionStore(),
        links=over.pop("links", None) or MemoryLinkStore(),
        providers={"graylog": provider or FakeCredentialProvider()},
        sealer=FernetSealer([KEY]), clock=over.pop("clock", None) or Clock(), poll_s=0.001,
        credential_form_url=over.pop("credential_form_url", "https://engine.example/connect/"),
        **over,
    )


def _state_of(url: str) -> str:
    return url.rsplit("/", 1)[1]


async def test_a_credential_connect_is_a_form_the_person_fills_and_a_grant_without_refresh() -> None:
    provider, store = FakeCredentialProvider(), MemoryConnectionStore()
    service = _credential_service(provider, store=store)
    url = await service.begin(OWNER, "graylog", return_to="post-1")
    assert url.startswith("https://engine.example/connect/") and len(_state_of(url)) > 20
    state = _state_of(url)
    form = await service.form_of(state)
    assert form is not None and (form.provider, form.hint, form.post_url) == ("graylog", provider.hint, url)
    assert await service.form_of(state) is not None  # drawn, not spent
    connected = await service.finish_with_credential(state, "tok-alice", form.csrf)
    assert (connected.owner, connected.provider, connected.account, connected.return_to) == (OWNER, "graylog", ALICE, "post-1")
    assert provider.identified == ["tok-alice"]
    grant = await service.grant(OWNER, "graylog")
    assert grant.token.reveal() == "tok-alice" and grant.account == ALICE
    assert await service.form_of(state) is None  # spent
    # Never refreshed: the token has no end, and no refresh token to turn.
    record = await store.get_connection(OWNER, "graylog")
    assert record is not None and (record.refresh_sealed, record.expires_at) == ("", "")
    assert (await service.grant(OWNER, "graylog")).token.reveal() == "tok-alice"


async def test_a_credential_form_posted_without_its_secret_is_forged_and_spends_the_link() -> None:
    service = _credential_service()
    state = _state_of(await service.begin(OWNER, "graylog"))
    with pytest.raises(LinkRefused) as refused:
        await service.finish_with_credential(state, "tok-alice", "not-the-secret")
    assert refused.value.reason == LINK_FORGED
    assert await service.form_of(state) is None
    with pytest.raises(LinkRefused) as again:
        await service.finish_with_credential(state, "tok-alice", "whatever")
    assert again.value.reason == LINK_EXPIRED
    assert await service.account(OWNER, "graylog") is None


async def test_a_credential_the_system_refuses_connects_nothing() -> None:
    provider = FakeCredentialProvider()
    service = _credential_service(provider)
    state = _state_of(await service.begin(OWNER, "graylog"))
    form = await service.form_of(state)
    assert form is not None
    with pytest.raises(LinkRefused) as refused:
        await service.finish_with_credential(state, "tok-nobody", form.csrf)
    assert refused.value.reason == CREDENTIAL_REJECTED and await service.account(OWNER, "graylog") is None
    provider.identify_error = ProviderUnavailable("down")
    state = _state_of(await service.begin(OWNER, "graylog"))
    form = await service.form_of(state)
    assert form is not None
    with pytest.raises(ProviderUnavailable):
        await service.finish_with_credential(state, "tok-alice", form.csrf)


async def test_a_credential_form_expires_and_belongs_to_its_person() -> None:
    clock = Clock()
    service = _credential_service(clock=clock)
    state = _state_of(await service.begin(OWNER, "graylog"))
    with pytest.raises(LinkRefused) as foreign:
        await service.finish_with_credential(state, "tok-alice", "x", owner="slack:U9")
    assert foreign.value.reason == LINK_FOREIGN
    state = _state_of(await service.begin(OWNER, "graylog"))
    clock.advance(601)
    assert await service.form_of(state) is None
    with pytest.raises(LinkRefused) as expired:
        await service.finish_with_credential(state, "tok-alice", "x")
    assert expired.value.reason == LINK_EXPIRED


async def test_the_rule_on_the_account_holds_for_a_credential_too() -> None:
    service = _credential_service(policy=Refuse("its email is not yours"))
    state = _state_of(await service.begin(OWNER, "graylog"))
    form = await service.form_of(state)
    assert form is not None
    with pytest.raises(LinkRefused) as refused:
        await service.finish_with_credential(state, "tok-alice", form.csrf)
    assert (refused.value.reason, refused.value.account, refused.value.detail) == (ACCOUNT_REFUSED, "alice", "its email is not yours")


async def test_a_credential_is_the_persons_to_end_so_a_disconnect_revokes_nothing() -> None:
    provider = FakeCredentialProvider()
    service = _credential_service(provider)
    state = _state_of(await service.begin(OWNER, "graylog"))
    form = await service.form_of(state)
    assert form is not None
    await service.finish_with_credential(state, "tok-alice", form.csrf)
    # A second connect replaces the first without revoking it either.
    provider.tokens["tok-alice-2"] = ALICE
    state = _state_of(await service.begin(OWNER, "graylog"))
    form = await service.form_of(state)
    assert form is not None
    await service.finish_with_credential(state, "tok-alice-2", form.csrf)
    assert (await service.grant(OWNER, "graylog")).token.reveal() == "tok-alice-2"
    ended = await service.disconnect(OWNER, "graylog")
    assert ended is not None and (ended.revoked, ended.revocable) == (False, False)
    assert provider.revoked == [] and await service.account(OWNER, "graylog") is None


async def test_a_credential_provider_without_a_form_cannot_be_begun_and_an_oauth_link_has_no_form() -> None:
    with pytest.raises(ProviderUnavailable, match="serves no form"):
        await _credential_service(credential_form_url="").begin(OWNER, "graylog")
    oauth = FakeProvider()
    service = _service(oauth)
    state, _ = oauth.consent(await service.begin(OWNER, "gitlab"))
    assert await service.form_of(state) is None
    with pytest.raises(LinkRefused) as refused:
        await service.finish_with_credential(state, "tok", "csrf")
    assert refused.value.reason == LINK_EXPIRED


# -- a credential the system renews ------------------------------------------------


class FakeRenewingProvider(FakeCredentialProvider):
    """A system that trades what the person entered for a pair that rotates on
    every renewal, the old ``keep`` dying each time — and that revokes nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.issued = 0
        self.live_keeps: set[str] = set()
        self.renew_error: Exception | None = None
        self.renewals: list[str] = []

    def _issue(self) -> Issued:
        self.issued += 1
        keep = f"keep-{self.issued}"
        self.live_keeps.add(keep)
        secret = f"secret-{self.issued}"
        self.tokens[secret] = ALICE
        return Issued(secret=secret, keep=keep, expires_in=3600)

    async def redeem(self, entered: str) -> Issued:
        if entered != "entered-by-alice":
            raise ProviderRejected("unknown credential")
        return self._issue()

    async def renew(self, keep: str) -> Issued:
        self.renewals.append(keep)
        if self.renew_error is not None:
            raise self.renew_error
        if keep not in self.live_keeps:
            raise ProviderRejected("keep is dead")
        self.live_keeps.discard(keep)
        return self._issue()


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


async def _connect_credential(service: Connections, credential: str, *, owner: str = OWNER, provider: str = "graylog"):
    state = _state_of(await service.begin(owner, provider))
    form = await service.form_of(state)
    assert form is not None
    return await service.finish_with_credential(state, credential, form.csrf)


async def test_a_credential_the_system_renews_is_redeemed_kept_and_renewed_like_a_grant() -> None:
    provider, store, clock = FakeRenewingProvider(), MemoryConnectionStore(), Clock()
    ended: list = []

    async def on_ended(e) -> None:
        ended.append(e)

    service = _credential_service(provider, store=store, clock=clock, refresh_skew_s=60.0, on_ended=on_ended)
    connected = await _connect_credential(service, "entered-by-alice")
    assert connected.account == ALICE and provider.identified == ["secret-1"]  # identified by the secret, not what was entered
    record = await store.get_connection(OWNER, "graylog")
    assert record is not None and record.refresh_sealed and record.expires_at and record.renewed_at == record.connected_at
    assert (await service.grant(OWNER, "graylog")).token.reveal() == "secret-1"
    # Near its end: renewed through the provider, the old keep dead, the record replaced under its version.
    clock.now += timedelta(seconds=3600 - 30)
    assert (await service.grant(OWNER, "graylog")).token.reveal() == "secret-2"
    assert provider.renewals == ["keep-1"] and "keep-1" not in provider.live_keeps
    renewed = await store.get_connection(OWNER, "graylog")
    assert renewed is not None and renewed.version == 1 and renewed.renewed_at == _iso(clock.now)
    # Refused at renewal: the connection ends, with its reason, and the application hears.
    clock.now += timedelta(seconds=3600 - 30)
    provider.live_keeps.clear()
    with pytest.raises(NotConnected) as refused:
        await service.grant(OWNER, "graylog")
    assert refused.value.reason == REASON_REJECTED and await store.get_connection(OWNER, "graylog") is None
    assert [(e.owner, e.provider, e.account, e.reason) for e in ended] == [(OWNER, "graylog", ALICE, REASON_REJECTED)]
    assert provider.revoked == []  # nothing of the person's is revoked by the engine
    # A credential the system will not redeem connects nothing.
    with pytest.raises(LinkRefused) as bad:
        await _connect_credential(service, "garbage")
    assert bad.value.reason == CREDENTIAL_REJECTED


async def test_the_application_hears_every_way_a_connection_ends() -> None:
    provider = FakeProvider()
    ended: list = []

    async def on_ended(e) -> None:
        ended.append((e.provider, e.account.username, e.reason))

    service = _service(provider, on_ended=on_ended)
    await _connect(service, provider)
    grant = await service.grant(OWNER, "gitlab")
    await service.forget(OWNER, grant)
    await _connect(service, provider)
    await service.disconnect(OWNER, "gitlab")
    # Refused at refresh: the access token still alive is revoked at the provider, and the ending named.
    await _connect(service, provider)
    provider.refresh_error = ProviderRejected("revoked at the provider")
    with pytest.raises(NotConnected) as refused:
        await service._refresh(OWNER, "gitlab", renew_now=True)  # noqa: SLF001 - the refresh path, without waiting out the clock
    assert refused.value.reason == REASON_REJECTED
    assert ended == [("gitlab", "alice", REASON_FORGOTTEN), ("gitlab", "alice", REASON_DISCONNECTED), ("gitlab", "alice", REASON_REJECTED)]
    assert provider.revoked[-1].startswith("access-")  # the live half of the rejected grant
    # Nothing there: never, not an ending.
    with pytest.raises(NotConnected) as never:
        await service.grant(OWNER, "gitlab")
    assert never.value.reason == "never"


async def test_idle_connections_at_a_renewing_provider_are_renewed_on_request() -> None:
    provider, store, clock = FakeRenewingProvider(), MemoryConnectionStore(), Clock()
    service = _credential_service(provider, store=store, clock=clock)
    await _connect_credential(service, "entered-by-alice")
    clock.now += timedelta(days=3)
    await _connect_credential(service, "entered-by-alice", owner="mattermost:u2")
    clock.now += timedelta(days=5)
    # Idle for a week: the first; the second was made five days ago.
    assert await service.renew_idle(timedelta(days=7)) == 1
    assert provider.renewals == ["keep-1"]
    first = await store.get_connection(OWNER, "graylog")
    assert first is not None and first.renewed_at == _iso(clock.now) and first.version == 1
    assert await service.renew_idle(timedelta(days=7)) == 0  # renewed now
    # One the system refuses ends, and is not counted.
    provider.live_keeps.clear()
    clock.now += timedelta(days=8)
    assert await service.renew_idle(timedelta(days=7)) == 0
    assert await store.get_connection(OWNER, "graylog") is None
    # A plain credential provider has nothing to renew: left alone.
    plain = _credential_service(FakeCredentialProvider())
    assert await plain.renew_idle(timedelta(days=1)) == 0


async def test_a_providers_connections_are_listed_for_the_application() -> None:
    provider, store, clock = FakeProvider(), MemoryConnectionStore(), Clock()
    service = _service(provider, store=store, clock=clock)
    await _connect(service, provider)
    clock.now += timedelta(hours=2)
    await _connect(service, provider, owner="mattermost:u2")
    listed = await service.accounts_at("gitlab")
    assert [(c.owner, c.account.username) for c in listed] == [(OWNER, "alice"), ("mattermost:u2", "alice")]
    assert listed[0].connected_at == clock.now - timedelta(hours=2)
    older = await service.accounts_at("gitlab", connected_before=clock.now - timedelta(hours=1))
    assert [c.owner for c in older] == [OWNER]


async def test_a_connection_the_keys_no_longer_open_ends_as_unreadable_and_is_told() -> None:
    provider, store = FakeProvider(), MemoryConnectionStore()
    await _connect(_service(provider, store=store, keys=[new_sealing_key()]), provider)
    ended: list = []

    async def on_ended(e) -> None:
        ended.append(e.reason)

    lost = _service(provider, store=store, keys=[new_sealing_key()], on_ended=on_ended)
    with pytest.raises(NotConnected) as refused:
        await lost.grant(OWNER, "gitlab")
    assert refused.value.reason == REASON_UNREADABLE and ended == [REASON_UNREADABLE]
    assert await store.get_connection(OWNER, "gitlab") is None


# --- tokens the application obtained itself ------------------------------------------


def _issued_elsewhere(provider: FakeProvider, *, account: ProviderAccount = ALICE) -> OAuthTokens:
    """Tokens another system issued for the person, to the same client."""
    provider.accounts["xw-access"] = account
    provider._next_account = account  # whom a refresh of them names
    provider.live_refresh.add("xw-refresh")
    return OAuthTokens("xw-access", "xw-refresh", 3600, "read_api")


async def test_tokens_the_application_brings_are_a_connection_once_the_provider_names_their_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider, heard, clock = FakeProvider(), [], Clock()

    async def on_connected(connected) -> None:
        heard.append(connected)

    service = _service(provider, clock=clock, on_connected=on_connected)
    with caplog.at_level(logging.INFO, logger="crucible.connections.audit"):
        connected = await service.connect_with_tokens(OWNER, "gitlab", _issued_elsewhere(provider), facts={"email": "a"})
    assert (connected.owner, connected.provider, connected.account, connected.started_by) == (OWNER, "gitlab", ALICE, OWNER)
    assert heard == [connected]
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "xw-access"
    lines = [r.getMessage() for r in caplog.records if r.name == "crucible.connections.audit"]
    assert lines == ["event=connect result=ok account=alice owner=mattermost:u1 provider=gitlab via=application"]
    assert "xw-" not in caplog.text
    # They renew as a grant of that provider does.
    clock.advance(3600)
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "access-1" and provider.refreshes == 1


async def test_tokens_the_provider_does_not_know_are_refused_and_nothing_is_kept() -> None:
    provider = FakeProvider()
    provider.identify_error = ProviderRejected("invalid_token")
    service = _service(provider)
    with pytest.raises(LinkRefused) as refused:
        await service.connect_with_tokens(OWNER, "gitlab", OAuthTokens("forged", "r"))
    assert refused.value.reason == CREDENTIAL_REJECTED
    assert await service.connected(OWNER) == {} and provider.revoked == []
    provider.identify_error = ProviderUnavailable("whoami down")
    with pytest.raises(ProviderUnavailable):
        await service.connect_with_tokens(OWNER, "gitlab", OAuthTokens("t", "r"))
    with pytest.raises(ProviderUnavailable):
        await service.connect_with_tokens(OWNER, "jira", OAuthTokens("t", "r"))  # no such provider here


async def test_tokens_the_application_brings_and_its_rule_refuses_are_its_own_to_keep() -> None:
    provider = FakeProvider()
    service = _service(provider, policy=Refuse("not the chat user's"))
    with pytest.raises(LinkRefused) as refused:
        await service.connect_with_tokens(OWNER, "gitlab", _issued_elsewhere(provider))
    assert (refused.value.reason, refused.value.account) == (ACCOUNT_REFUSED, "alice")
    assert await service.connected(OWNER) == {} and provider.revoked == []  # issued to the application, not revoked


async def test_tokens_the_application_brings_replace_a_connection_and_follow_the_owner_rule() -> None:
    provider, owners = FakeProvider(), _Owners()
    service = _service(provider, owners=owners)
    state, code = provider.consent(await service.begin("slack:U1", "gitlab"))
    await service.finish(state, code)  # person:7, through a link
    connected = await service.connect_with_tokens("mattermost:u1", "gitlab", _issued_elsewhere(provider))
    assert (connected.owner, connected.started_by) == ("person:7", "mattermost:u1")
    assert provider.revoked == ["refresh-1"]  # the grant it replaced
    assert (await service.grant("person:7", "gitlab")).token.reveal() == "xw-access"


async def test_a_credential_the_application_brings_needs_no_form() -> None:
    provider = FakeCredentialProvider()
    service = _credential_service(provider, credential_form_url="")
    connected = await service.connect_with_tokens(OWNER, "graylog", OAuthTokens("tok-alice"))
    assert connected.account == ALICE and provider.identified == ["tok-alice"]
    assert (await service.grant(OWNER, "graylog")).token.reveal() == "tok-alice"


async def test_the_same_tokens_handed_over_again_keep_the_connection_they_are() -> None:
    provider = FakeProvider()
    service = _service(provider)
    await service.connect_with_tokens(OWNER, "gitlab", _issued_elsewhere(provider))
    await service.connect_with_tokens(OWNER, "gitlab", _issued_elsewhere(provider))  # every sign-in, say
    assert provider.revoked == []
    assert (await service.grant(OWNER, "gitlab")).token.reveal() == "xw-access"
    # The access token alone is still that grant.
    await service.connect_with_tokens(OWNER, "gitlab", OAuthTokens("xw-access"))
    await service.connect_with_tokens(OWNER, "gitlab", OAuthTokens("xw-access"))
    assert provider.revoked == []
    # Other tokens are another grant, and the one they replace is revoked.
    await _connect(service, provider)
    assert provider.revoked == ["xw-access"]

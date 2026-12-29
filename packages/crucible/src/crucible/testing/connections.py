# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Connected accounts kept in memory, for tests: the same semantics as the
real stores — the lease, the conditional writes, the single-use link."""

import asyncio
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

from crucible.connections import OAuthTokens, ProviderAccount, ProviderRejected
from crucible.connections.pkce import code_challenge
from crucible.store.base import ConnectionLinkRecord, ConnectionRecord


class MemoryConnectionStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str], ConnectionRecord] = {}
        self._leases: dict[tuple[str, str], str] = {}

    async def get_connection(self, owner: str, provider: str) -> ConnectionRecord | None:
        return self._records.get((owner, provider))

    async def list_connections(self, owner: str) -> list[ConnectionRecord]:
        return sorted((r for (o, _), r in self._records.items() if o == owner), key=lambda r: r.provider)

    async def list_connections_at(self, provider: str, *, connected_before: str | None = None) -> list[ConnectionRecord]:
        found = (r for (_, p), r in self._records.items() if p == provider)
        if connected_before is not None:
            found = (r for r in found if r.connected_at < connected_before)
        return sorted(found, key=lambda r: (r.connected_at, r.owner))

    async def save_connection(self, record: ConnectionRecord) -> None:
        key = (record.owner, record.provider)
        self._records[key] = record
        self._leases.pop(key, None)

    async def move_connection(self, owner: str, provider: str, *, to: str) -> bool:
        if (to, provider) in self._records or (owner, provider) not in self._records:
            return False
        record = self._records.pop((owner, provider))
        self._records[(to, provider)] = replace(record, owner=to)
        lease = self._leases.pop((owner, provider), None)
        if lease is not None:
            self._leases[(to, provider)] = lease
        return True

    async def claim_refresh(
        self, owner: str, provider: str, *, connect_id: str, version: int, now: str, until: str
    ) -> bool:
        key = (owner, provider)
        if not self._is(key, connect_id, version):
            return False
        lease = self._leases.get(key)
        if lease is not None and lease > now:
            return False
        self._leases[key] = until
        return True

    async def release_refresh(self, owner: str, provider: str, *, connect_id: str, version: int) -> None:
        key = (owner, provider)
        if self._is(key, connect_id, version):
            self._leases.pop(key, None)

    async def replace_connection(self, record: ConnectionRecord, *, expected_version: int) -> bool:
        key = (record.owner, record.provider)
        if not self._is(key, record.connect_id, expected_version):
            return False
        self._records[key] = replace(record)
        self._leases.pop(key, None)
        return True

    async def delete_connection(
        self, owner: str, provider: str, *, connect_id: str | None = None, version: int | None = None
    ) -> bool:
        key = (owner, provider)
        record = self._records.get(key)
        if record is None:
            return False
        if (connect_id is not None and record.connect_id != connect_id) or (version is not None and record.version != version):
            return False
        del self._records[key]
        self._leases.pop(key, None)
        return True

    def _is(self, key: tuple[str, str], connect_id: str, version: int) -> bool:
        record = self._records.get(key)
        return record is not None and record.connect_id == connect_id and record.version == version


class MemoryLinkStore:
    def __init__(self) -> None:
        self._links: dict[str, ConnectionLinkRecord] = {}

    async def put_link(self, link: ConnectionLinkRecord) -> None:
        self._links[link.state_digest] = link

    async def peek_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        return self._links.get(state_digest)

    async def take_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        return self._links.pop(state_digest, None)


ALICE = ProviderAccount(id="7", username="alice", name="Alice", email="alice@example.com")


class FakeOAuthProvider:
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

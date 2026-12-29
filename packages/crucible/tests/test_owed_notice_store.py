# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The OwedNoticeStore facet, on every backend: a notice said to a conversation
with no turn running is kept for the caller its last turn ran for, replayed
once, and forgotten when nobody came back."""

from crucible.ports.owed_notices import OwedNotice
from crucible.store.base import Store

T0 = "2026-11-28T10:00:00+00:00"
T1 = "2026-11-28T10:00:30+00:00"
T2 = "2026-11-28T11:00:00+00:00"


async def test_a_conversation_owes_its_callers_notices_and_nobodys_until_settled(store: Store) -> None:
    await store.owe_notice(OwedNotice("portal:c1", "portal/u-7", "asker_turn_ended", "called off", T1))
    await store.owe_notice(OwedNotice("portal:c1", "", "engine_restarted", "restarted", T0))  # nobody's: whoever comes back
    await store.owe_notice(OwedNotice("portal:c1", "portal/u-9", "answer_refused", "not yours", T0))
    await store.owe_notice(OwedNotice("portal:c2", "portal/u-7", "x", "elsewhere", T0))
    mine = await store.owed_notices("portal:c1", "portal/u-7")
    assert [(n.code, n.owner) for n in mine] == [("engine_restarted", ""), ("asker_turn_ended", "portal/u-7")]  # oldest first
    assert [n.code for n in await store.owed_notices("portal:c1", "portal/u-9")] == ["engine_restarted", "answer_refused"]
    await store.settle_notices("portal:c1", "portal/u-7")
    assert await store.owed_notices("portal:c1", "portal/u-7") == []
    assert [n.code for n in await store.owed_notices("portal:c1", "portal/u-9")] == ["answer_refused"]  # theirs stays
    assert [n.text for n in await store.owed_notices("portal:c2", "portal/u-7")] == ["elsewhere"]
    assert await store.drop_notices_before(T2) == 2  # nobody came back for the rest
    assert await store.owed_notices("portal:c1", "portal/u-9") == [] and await store.owed_notices("portal:c2", "portal/u-7") == []

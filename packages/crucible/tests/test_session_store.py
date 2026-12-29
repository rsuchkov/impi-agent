# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The session inventory, asked of every backend (crucible/store/base.py).

Nothing here names an implementation: the `store` fixture hands over whichever
backend the run is exercising, so a second one has to answer these the same way
the first does. What is true only of the relational store — its files, its
revisions, its dialects — lives in test_sql_store.py.
"""

import re

import pytest

from crucible.ports.agent.session_notes import SessionNote
from crucible.ports.chat.types import KIND_DM, KIND_THREAD
from crucible.runtimes.common.memory import safe_session_id as _safe_session_id
from crucible.store import clock, derive_runtime_session_id
from crucible.store.base import InteractionRecord, Store
from tests.conftest import StoreBackend


async def test_get_or_create_is_idempotent(store: Store) -> None:
    first, created_first = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    second, created_second = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)

    assert created_first is True
    assert created_second is False
    assert first == second
    assert first.runtime_session_id == "assistant--root1"
    assert first.kind == KIND_THREAD
    assert len(await store.list()) == 1


async def test_same_conversation_different_agents_are_distinct(store: Store) -> None:
    a, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    b, _ = await store.get_or_create("developer", "ch1", "root1", KIND_THREAD)

    assert a.runtime_session_id != b.runtime_session_id
    assert len(await store.list()) == 2
    assert [r.agent for r in await store.list("developer")] == ["developer"]


async def test_records_survive_reopen(stores: StoreBackend) -> None:
    # Restarting the engine must not lose the inventory, whatever holds it.
    store = stores.open()
    await store.get_or_create("assistant", "dmch", "dmch", KIND_DM)
    await store.close()

    reopened = stores.open()
    try:
        records = await reopened.list()
        assert len(records) == 1
        assert records[0].conversation_id == "dmch"
        assert records[0].kind == KIND_DM
    finally:
        await reopened.close()


async def test_touch_updates_last_active(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # last_active is second-resolution, so a touch in the same second as the
    # create would be indistinguishable from one that never wrote. Move the
    # clock instead of the row: it works the same for every backend.
    monkeypatch.setattr(clock, "now_iso", lambda: "2000-01-01T00:00:00+00:00")
    record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-01-01T00:00:00+00:00")

    await store.touch("assistant", "root1")

    refreshed = (await store.list())[0]
    assert refreshed.last_active == "2026-01-01T00:00:00+00:00"
    assert refreshed.created_at == record.created_at  # and the birthday is left alone


async def test_delete_returns_record_and_removes_row(store: Store) -> None:
    await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)

    deleted = await store.delete("assistant", "root1")
    assert deleted is not None and deleted.conversation_id == "root1"
    assert await store.delete("assistant", "root1") is None
    assert await store.list() == []


def test_derived_ids_are_already_safe_for_pi() -> None:
    # CONTRACT: store-derived ids must pass pi's sanitizer unchanged, or the
    # DB inventory and pi's on-disk files drift apart in naming.
    for agent, conv in (
        ("assistant", "8psmi44tz0m1oq5g7fmumtdqcr"),  # MM post id
        ("agent-builder", "wjmu5xdznjruxezxj3mhew4usr"),
        ("dev.agent", "root_id-123"),
    ):
        derived = derive_runtime_session_id(agent, conv)
        assert _safe_session_id(derived) == derived


def test_derive_sanitizes_hostile_input() -> None:
    # Non-ASCII input on purpose: exercises the sanitizer alphabet. What the
    # coercion dropped comes back as a digest, so the key stays distinct.
    assert re.fullmatch(r"1-[0-9a-f]{12}", derive_runtime_session_id("агент", "тред/1"))
    assert re.fullmatch(r"session-[0-9a-f]{12}", derive_runtime_session_id("///", "///"))


def test_derive_is_a_pure_function_of_its_input() -> None:
    first = derive_runtime_session_id("assistant", "svc:john@x")
    assert first == derive_runtime_session_id("assistant", "svc:john@x")
    assert first != derive_runtime_session_id("assistant", "svc:john-x")
    assert first != derive_runtime_session_id("assistant", "svc-john:x")


async def test_two_conversations_never_share_a_runtime_key(store: Store) -> None:
    # `john@x` and `john-x` both coerce to `john-x`; without the digest they
    # would resume one another's memory.
    first, _ = await store.get_or_create("assistant", "ch1", "john@x", KIND_DM)
    second, _ = await store.get_or_create("assistant", "ch1", "john-x", KIND_DM)
    assert first.runtime_session_id != second.runtime_session_id
    assert await store.get_by_runtime_session(first.runtime_session_id) == first
    assert await store.get_by_runtime_session(second.runtime_session_id) == second



async def test_get_by_runtime_session_reverse_lookup(store: Store) -> None:
    rec, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    found = await store.get_by_runtime_session(rec.runtime_session_id)
    assert found is not None
    assert found.channel_id == "ch1" and found.conversation_id == "root1"
    assert await store.get_by_runtime_session("nope") is None


async def test_interaction_is_one_shot(store: Store) -> None:
    rec = InteractionRecord(
        interaction_id="i1", token="tok", agent="assistant",
        channel_id="ch1", conversation_id="root1", kind=KIND_THREAD,
        created_at="2026-01-01T00:00:00+00:00",
    )
    await store.create_interaction(rec)
    taken = await store.take_interaction("tok")
    assert taken is not None and taken.conversation_id == "root1"
    # second click with the same token gets nothing (consumed)
    assert await store.take_interaction("tok") is None
    assert await store.take_interaction("unknown") is None


async def test_touch_updates_last_user_when_given(store: Store) -> None:
    await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD, user_id="u1")
    await store.touch("assistant", "root1", user_id="u2")
    rec = await store.get_by_runtime_session(
        derive_runtime_session_id("assistant", "root1")
    )
    assert rec is not None and rec.last_user_id == "u2"
    # touch without a user_id leaves it intact
    await store.touch("assistant", "root1")
    rec2 = await store.get_by_runtime_session(
        derive_runtime_session_id("assistant", "root1")
    )
    assert rec2 is not None and rec2.last_user_id == "u2"


async def test_answered_messages_are_forgotten_after_their_retention(
    store: Store, monkeypatch
) -> None:
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-10-01T00:00:00+00:00")
    assert await store.mark_processed("assistant", "old-post") is True
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-10-03T00:00:00+00:00")
    assert await store.mark_processed("assistant", "newer-post") is True

    forgotten = await store.prune_processed(before="2026-10-02T00:00:00+00:00")

    assert forgotten == 1
    assert await store.mark_processed("assistant", "old-post") is True  # forgotten: first sight again
    assert await store.mark_processed("assistant", "newer-post") is False  # kept: still a replay


async def test_an_engine_turn_is_stamped_on_the_conversation_and_listed_since(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A person's turn leaves no stamp; the engine's does, and the listing
    # answers "which conversations moved since" without reading them all.
    await store.get_or_create("assistant", "ch1", "portal:c1", KIND_DM, user_id="u1")
    await store.get_or_create("assistant", "ch2", "portal:c2", KIND_DM, user_id="u1")
    await store.get_or_create("scribe", "ch3", "portal:c3", KIND_DM, user_id="u1")
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-10-15T10:00:00+00:00")
    await store.touch("assistant", "portal:c1")
    await store.touch("scribe", "portal:c3", engine_turn=True)
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-10-15T10:05:00+00:00")
    await store.touch("assistant", "portal:c2", user_id="u1", engine_turn=True)

    c1 = await store.get_by_runtime_session(derive_runtime_session_id("assistant", "portal:c1"))
    c2 = await store.get_by_runtime_session(derive_runtime_session_id("assistant", "portal:c2"))
    assert c1 is not None and c1.last_engine_turn_at == ""
    assert c2 is not None and c2.last_engine_turn_at == "2026-10-15T10:05:00+00:00"
    assert c2.last_active == c2.last_engine_turn_at and c2.last_user_id == "u1"

    since = [r.conversation_id for r in await store.recent_engine_turns("assistant", "2026-10-15T10:00:00+00:00")]
    assert since == ["portal:c2"]  # the other agent's and the untouched one are not listed
    assert await store.recent_engine_turns("assistant", "2026-10-15T10:06:00+00:00") == []


async def test_a_cut_short_note_is_kept_until_it_is_cleared(store: Store) -> None:
    await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    assert (await store.list())[0].cut_short == ""
    await store.set_cut_short("assistant", "root1", "The turn before this one was stopped.")
    assert (await store.list())[0].cut_short == "The turn before this one was stopped."
    await store.set_cut_short("assistant", "root1", "")
    assert (await store.list())[0].cut_short == ""


async def test_the_first_message_already_says_which_gateway_it_came_through(store: Store) -> None:
    """The speaker's gateway is recorded on arrival, with the speaker — not at
    the end of the turn — so a card raised mid-turn on the first turn of a
    conversation is addressed to the person where they wrote from."""
    record, created = await store.get_or_create("assistant", "C1", "task-7", KIND_THREAD, user_id="u1", gateway="slack")
    assert created and (record.last_user_id, record.last_gateway) == ("u1", "slack")
    record, created = await store.get_or_create("assistant", "C1", "task-7", KIND_THREAD, user_id="u2", gateway="http")
    assert not created and (record.last_user_id, record.last_gateway) == ("u2", "http")


async def test_a_session_note_is_kept_on_the_conversations_record(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime's id of the conversation's session and the mode a client
    chose, written apart and read together; forgotten, both go and the
    record stays."""
    record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    other, _ = await store.get_or_create("assistant", "ch1", "root2", KIND_THREAD)
    rsid = record.runtime_session_id
    assert await store.session_note("assistant", rsid) is None
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-12-20T10:00:00+00:00")
    await store.note_resume_id("assistant", rsid, "sess-1")
    assert await store.session_note("assistant", rsid) == SessionNote("sess-1", "", "2026-12-20T10:00:00+00:00")
    # The mode keeps the id; a later id keeps the mode.
    await store.note_session_mode("assistant", rsid, "acceptEdits")
    monkeypatch.setattr(clock, "now_iso", lambda: "2026-12-20T11:00:00+00:00")
    await store.note_resume_id("assistant", rsid, "sess-2")
    assert await store.session_note("assistant", rsid) == SessionNote("sess-2", "acceptEdits", "2026-12-20T11:00:00+00:00")
    # Another conversation's, and another agent's under the same key, are their own.
    assert await store.session_note("assistant", other.runtime_session_id) is None
    assert await store.session_note("developer", rsid) is None
    await store.note_resume_id("developer", rsid, "theirs")
    assert (await store.session_note("assistant", rsid) or SessionNote()).resume_id == "sess-2"
    # Not part of the inventory record.
    assert await store.get_by_runtime_session(rsid) == record
    await store.forget_session_note("assistant", rsid)
    assert await store.session_note("assistant", rsid) is None
    assert await store.get_by_runtime_session(rsid) == record


async def test_a_mode_alone_is_a_note(store: Store) -> None:
    record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    await store.note_session_mode("assistant", record.runtime_session_id, "plan")
    assert await store.session_note("assistant", record.runtime_session_id) == SessionNote(session_mode="plan")


async def test_a_session_note_goes_with_its_record_and_is_kept_for_no_conversation(store: Store) -> None:
    """Deleting the conversation takes its note; one made again starts with
    none. A session the store holds no conversation for is noted nowhere."""
    record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    await store.note_resume_id("assistant", record.runtime_session_id, "sess-1")
    await store.note_session_mode("assistant", record.runtime_session_id, "plan")
    await store.delete("assistant", "root1")
    again, created = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    assert created and again.runtime_session_id == record.runtime_session_id
    assert await store.session_note("assistant", record.runtime_session_id) is None
    await store.note_resume_id("assistant", "assistant--nobody", "sess-x")
    await store.note_session_mode("assistant", "assistant--nobody", "plan")
    assert await store.session_note("assistant", "assistant--nobody") is None
    assert [r.conversation_id for r in await store.list()] == ["root1"]


async def test_a_session_note_survives_reopen(stores: StoreBackend) -> None:
    store = stores.open()
    try:
        record, _ = await store.get_or_create("assistant", "dmch", "dmch", KIND_DM)
        await store.note_resume_id("assistant", record.runtime_session_id, "sess-1")
        await store.note_session_mode("assistant", record.runtime_session_id, "plan")
    finally:
        await store.close()
    reopened = stores.open()
    try:
        note = await reopened.session_note("assistant", record.runtime_session_id)
        assert note is not None and (note.resume_id, note.session_mode) == ("sess-1", "plan")
    finally:
        await reopened.close()


async def test_a_conversation_remembers_where_it_is_on_each_gateway_and_which_spoke_last(store: Store) -> None:
    from crucible.store.base import GatewayAddress, gateway_addresses

    await store.get_or_create("assistant", "C1", "task-7", KIND_THREAD)
    assert gateway_addresses((await store.list())[0]) == {} and (await store.list())[0].last_gateway == ""

    await store.set_gateway_address("assistant", "task-7", "slack", GatewayAddress("C1", "1700.1", KIND_THREAD))
    await store.set_gateway_address("assistant", "task-7", "http", GatewayAddress("portal:u1", "portal:task-7", KIND_DM))
    await store.get_or_create("assistant", "C1", "task-7", KIND_THREAD, gateway="http")  # a message arrived there
    record = (await store.list())[0]
    assert gateway_addresses(record) == {
        "slack": GatewayAddress("C1", "1700.1", KIND_THREAD),
        "http": GatewayAddress("portal:u1", "portal:task-7", KIND_DM),
    }
    assert record.last_gateway == "http"
    # An address moved: written again, the others kept.
    await store.set_gateway_address("assistant", "task-7", "slack", GatewayAddress("C2", "1800.1", KIND_THREAD))
    assert gateway_addresses((await store.list())[0])["slack"].channel_id == "C2"
    await store.touch("assistant", "task-7")  # the end of a turn leaves it
    await store.get_or_create("assistant", "C1", "task-7", KIND_THREAD)  # as does an arrival that names none
    assert (await store.list())[0].last_gateway == "http"
    # A record the store does not have is left alone, not created.
    await store.set_gateway_address("assistant", "nowhere", "slack", GatewayAddress("C", "1", KIND_DM))
    assert len(await store.list()) == 1


async def test_a_conversation_holds_cards_outside_a_turn_until_their_verdict(store: Store) -> None:
    """A card raised elsewhere and forwarded to a gateway with no turn running
    there is kept by the store — every replica of the gateway shows it — and
    goes when the verdict comes. The same post again is a rewrite, not a second card."""
    from crucible.ports.held_cards import HeldCard

    first = HeldCard("http", "portal:c1", "p1", "assistant", '{"a": 1}', "[]", "2026-10-25T10:00:00+00:00")
    second = HeldCard("http", "portal:c1", "p2", "assistant", '{"a": 2}', "[]", "2026-10-25T10:00:01+00:00")
    elsewhere = HeldCard("http", "portal:c2", "p3", "assistant", "{}", "[]", "2026-10-25T10:00:02+00:00")
    for card in (second, first, elsewhere):
        await store.hold_card(card)
    assert [c.post_id for c in await store.held_cards("http", "portal:c1")] == ["p1", "p2"]  # oldest first
    assert await store.held_cards("ws", "portal:c1") == []  # another gateway's conversation of the same name
    assert await store.held_card("p3") == elsewhere and await store.held_card("nope") is None
    await store.hold_card(HeldCard("http", "portal:c1", "p1", "assistant", '{"a": 1, "still": true}', '[{"id": "x"}]', "later"))
    held = await store.held_card("p1")
    assert held is not None and held.card == '{"a": 1, "still": true}' and held.actions == '[{"id": "x"}]'
    assert [c.post_id for c in await store.held_cards("http", "portal:c1")] == ["p1", "p2"]  # a rewrite keeps its place
    await store.release_card("p1")
    await store.release_card("p1")  # gone already: nothing to say
    assert [c.post_id for c in await store.held_cards("http", "portal:c1")] == ["p2"]

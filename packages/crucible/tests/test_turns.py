# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""TurnScope and TurnRegistry: what belongs to one turn, bound for its length."""

import pickle

import pytest

from crucible.ports.turn import TurnPlace, TurnScope, TurnSecrets
from crucible.turns import TurnRegistry


def test_secrets_name_what_they_hold_and_never_say_it() -> None:
    secrets = TurnSecrets({"cookie": "JSESSIONID=abc123", "token": "t0ps3cret"})
    assert secrets.get("cookie") == "JSESSIONID=abc123"
    assert "cookie" in secrets and secrets.get("missing") is None
    assert secrets.names() == frozenset({"cookie", "token"})
    shown = f"{secrets!r} {secrets}"
    assert "abc123" not in shown and "t0ps3cret" not in shown
    assert "cookie" in shown  # the names are fine; a reader may know what was there
    with pytest.raises(TypeError):
        pickle.dumps(secrets)


def test_a_scope_shows_no_secret_either() -> None:
    scope = TurnScope("t1", TurnSecrets({"cookie": "abc123"}), {"request_id": "r-9"})
    assert "abc123" not in repr(scope)
    assert "r-9" in repr(scope)
    scope.flag("session_expired")
    assert scope.flags == {"session_expired"}


async def test_the_registry_knows_the_turn_only_while_it_is_bound() -> None:
    registry = TurnRegistry()
    scope = TurnScope("t1")
    assert registry.current("assistant--c1") is None
    async with registry.bind("assistant--c1", scope):
        assert registry.current("assistant--c1") is scope
        assert registry.current("assistant--c2") is None  # another conversation
        token = registry.turn_token("assistant--c1")
        assert token is not None and registry.turn_token("assistant--c2") is None
    assert registry.current("assistant--c1") is None and registry.turn_token("assistant--c1") is None
    # A turn bound with no scope — every chat gateway's — is a turn all the same,
    # and a later turn on the same session is another one.
    async with registry.bind("assistant--c3", None):
        first = registry.turn_token("assistant--c3")
        assert registry.current("assistant--c3") is None and first is not None
    async with registry.bind("assistant--c3", None):
        assert registry.turn_token("assistant--c3") is not first


async def test_binding_over_a_bound_turn_restores_it_afterwards() -> None:
    registry = TurnRegistry()
    first, second = TurnScope("t1"), TurnScope("t2")
    async with registry.bind("s", first):
        async with registry.bind("s", second):
            assert registry.current("s") is second
        assert registry.current("s") is first
    assert registry.current("s") is None


async def test_a_failing_turn_still_unbinds() -> None:
    registry = TurnRegistry()
    with pytest.raises(RuntimeError):
        async with registry.bind("s", TurnScope("t1")):
            raise RuntimeError("the runtime died")
    assert registry.current("s") is None


async def test_the_registry_knows_where_the_turn_answers_only_while_it_is_bound() -> None:
    # A message with nothing per turn (no scope) is still a turn with a place:
    # the thread under the person's message, in a direct message answered so.
    registry = TurnRegistry()
    place = TurnPlace("slack", "1700.1")
    assert registry.place("s") is None
    async with registry.bind("s", None, place=place):
        assert registry.place("s") == place and registry.current("s") is None
        assert registry.place("other") is None
    assert registry.place("s") is None
    async with registry.bind("s", TurnScope("t1")):
        assert registry.place("s") is None  # a turn bound without a place has none


async def test_a_turn_is_told_what_happens_to_it_only_while_it_is_bound() -> None:
    registry = TurnRegistry()
    told: list[object] = []
    registry.feed("s", "too early")  # nobody bound: nothing happens
    async with registry.bind("s", None, events=told.append):
        registry.feed("s", "a card is up")
        registry.feed("other", "not this turn")
    registry.feed("s", "too late")
    assert told == ["a card is up"]
    async with registry.bind("s", None):
        registry.feed("s", "a turn that listens to nothing")  # harmless
    assert told == ["a card is up"]

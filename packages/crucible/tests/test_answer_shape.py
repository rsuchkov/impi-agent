# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""An answer held to a JSON schema (``crucible.answer_shape``)."""

import pytest

from crucible.answer_shape import OffSchema, shaped, shaped_or_none

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


def test_the_text_is_read_as_the_object_the_schema_describes() -> None:
    assert shaped('{"ok": true}', SCHEMA) == {"ok": True}


def test_a_code_fence_around_the_json_is_forgiven() -> None:
    assert shaped('```json\n{"ok": false}\n```', SCHEMA) == {"ok": False}


def test_what_is_not_json_or_not_the_shape_says_why() -> None:
    with pytest.raises(OffSchema, match="^not JSON"):
        shaped("Sure! Here you go.", SCHEMA)
    with pytest.raises(OffSchema) as missed:
        shaped('{"ok": "yes"}', SCHEMA)
    assert "is not of type 'boolean'" in missed.value.why and "(at ok)" in missed.value.why
    with pytest.raises(OffSchema, match="'ok' is a required property"):
        shaped("{}", SCHEMA)


def test_a_broken_schema_is_said_to_be_the_schema_s_fault() -> None:
    with pytest.raises(OffSchema, match="^the schema itself is not valid"):
        shaped("{}", {"type": "nothing"})


def test_a_result_carries_the_object_only_when_asked_and_matching() -> None:
    assert shaped_or_none('{"ok": true}', SCHEMA) == {"ok": True}
    assert shaped_or_none('{"ok": true}', None) is None
    assert shaped_or_none("", SCHEMA) is None
    assert shaped_or_none("nope", SCHEMA) is None

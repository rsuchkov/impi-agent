"""An answer held to a JSON schema (``crucible.answer_shape``)."""

from crucible.answer_shape import shaped

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


def test_the_text_is_read_as_the_object_the_schema_describes() -> None:
    assert shaped('{"ok": true}', SCHEMA) == ({"ok": True}, "")


def test_a_code_fence_around_the_json_is_forgiven() -> None:
    assert shaped('```json\n{"ok": false}\n```', SCHEMA) == ({"ok": False}, "")


def test_what_is_not_json_or_not_the_shape_says_why() -> None:
    data, missed = shaped("Sure! Here you go.", SCHEMA)
    assert data is None and missed.startswith("not JSON")
    data, missed = shaped('{"ok": "yes"}', SCHEMA)
    assert data is None and "is not of type 'boolean'" in missed and "(at ok)" in missed
    data, missed = shaped("{}", SCHEMA)
    assert data is None and "'ok' is a required property" in missed


def test_a_broken_schema_is_said_to_be_the_schema_s_fault() -> None:
    data, missed = shaped("{}", {"type": "nothing"})
    assert data is None and missed.startswith("the schema itself is not valid")

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""An answer held to a JSON schema — what a program that started a turn asked
for (``TurnRequest.output_schema``): the agent's final text, read as JSON, is
the object the schema describes or it is not, and the one word of why.
"""

import json
import re
from collections.abc import Mapping
from typing import Any

import jsonschema

_FENCE = re.compile(r"\A\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n\s*```\s*\Z", re.DOTALL)


class OffSchema(ValueError):
    """The text is not the object the schema describes: ``why`` says what is
    missing or wrong, in words the model is asked again with."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def shaped(text: str, schema: Mapping[str, Any]) -> Any:
    """The text as the object ``schema`` describes. Raises ``OffSchema`` for
    text that is not JSON, or JSON the schema refuses. A code fence around the
    JSON is forgiven: models write one whatever they are told."""
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced is not None:
        body = fenced.group(1).strip()
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise OffSchema(f"not JSON: {exc}") from exc
    try:
        jsonschema.validate(data, dict(schema))
    except jsonschema.SchemaError as exc:
        raise OffSchema(f"the schema itself is not valid: {exc.message}") from exc
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        raise OffSchema(f"{exc.message}" + (f" (at {where})" if where else "")) from exc
    return data


def shaped_or_none(text: str, schema: Mapping[str, Any] | None) -> Any:
    """The object when a schema was asked and the text matches it; None
    otherwise — for a result that carries the text either way."""
    if schema is None or not text:
        return None
    try:
        return shaped(text, schema)
    except OffSchema:
        return None

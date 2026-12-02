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


def shaped(text: str, schema: Mapping[str, Any]) -> tuple[Any, str]:
    """The text as the object ``schema`` describes, and "" — or None and why
    not: not JSON, or JSON the schema refuses. A code fence around the JSON
    is forgiven: models write one whatever they are told."""
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced is not None:
        body = fenced.group(1).strip()
    try:
        data = json.loads(body)
    except ValueError as exc:
        return None, f"not JSON: {exc}"
    try:
        jsonschema.validate(data, dict(schema))
    except jsonschema.SchemaError as exc:
        return None, f"the schema itself is not valid: {exc.message}"
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        return None, f"{exc.message}" + (f" (at {where})" if where else "")
    return data, ""

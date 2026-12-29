# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The words of a Slack message: its text, and what its blocks and its legacy
attachments say beyond it.

A bot's ``text`` is often only the line a notification shows; the answer is
in ``section``, ``header``, ``context`` and ``markdown`` blocks, or in the
attachments an integration posts. A person's message has the same words in
its text and in its ``rich_text`` block, so ``rich_text`` is read only where
there is no text. Buttons, dividers and inputs say nothing; a link preview
Slack unfurled is the linked page's, not the message's. Slack's own syntax
(``<url|label>``, ``<@U…>``) is kept as written.
"""

from typing import Any

from crucible.gateways.message_parts import attachment_parts, joined_parts, payload_str


def message_text(message: dict[str, Any]) -> str:
    """What ``message`` (a ``message`` event, or one of the API's messages)
    says: its text, then each part of its blocks and attachments that says
    something more — the rule is ``joined_parts``'s. "" when it says nothing
    in words (a file alone, say)."""
    if not isinstance(message, dict):
        return ""
    text = payload_str(message.get("text"))
    parts = _block_parts(message.get("blocks"), rich_text=not text.strip())
    attachments = message.get("attachments")
    for attachment in attachments if isinstance(attachments, list) else ():
        if not isinstance(attachment, dict) or _unfurled(attachment):
            continue
        parts += attachment_parts(
            attachment, link=_slack_link, blocks=_block_parts(attachment.get("blocks"), rich_text=True)
        )
    return joined_parts(text, parts)


def _unfurled(attachment: dict[str, Any]) -> bool:
    """Whether Slack added this attachment to preview a link in the message."""
    return bool(attachment.get("from_url") or attachment.get("original_url") or attachment.get("is_app_unfurl"))


def _slack_link(url: str, label: str) -> str:
    return f"<{url}|{label}>"


def _text_of(obj: object) -> str:
    """The string of a text object (``{"type": "mrkdwn", "text": …}``)."""
    return payload_str(obj.get("text")) if isinstance(obj, dict) else ""


def _block_parts(blocks: object, *, rich_text: bool) -> list[str]:
    """What each block says, in block order; ``rich_text`` blocks only when
    asked for."""
    parts: list[str] = []
    for block in blocks if isinstance(blocks, list) else ():
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "section":
            parts.append(_text_of(block.get("text")))
            fields = block.get("fields")
            parts += [_text_of(field) for field in (fields if isinstance(fields, list) else ())]
        elif kind == "header":
            parts.append(_text_of(block.get("text")))
        elif kind == "context":
            elements = block.get("elements")
            parts.append(" ".join(
                said for element in (elements if isinstance(elements, list) else ())
                if isinstance(element, dict) and element.get("type") in ("mrkdwn", "plain_text")
                and (said := _text_of(element).strip())
            ))
        elif kind == "markdown":
            parts.append(payload_str(block.get("text")))
        elif kind == "image":
            alt = payload_str(block.get("alt_text")).strip()
            parts.append(f"(image: {alt})" if alt else "")
        elif kind == "rich_text" and rich_text:
            parts.append(_rich_text(block))
    return [part for part in parts if part.strip()]


def _rich_text(block: dict[str, Any]) -> str:
    """A ``rich_text`` block as the text Slack would have put beside it."""
    lines: list[str] = []
    elements = block.get("elements")
    for element in elements if isinstance(elements, list) else ():
        if not isinstance(element, dict):
            continue
        kind = element.get("type")
        if kind == "rich_text_section":
            lines.append(_inline(element.get("elements")))
        elif kind == "rich_text_preformatted":
            lines.append(f"```\n{_inline(element.get('elements'))}\n```")
        elif kind == "rich_text_quote":
            lines.append("\n".join(f"> {line}" for line in _inline(element.get("elements")).split("\n")))
        elif kind == "rich_text_list":
            lines += _list_items(element)
    return "\n".join(line for line in lines if line.strip())


def _list_items(element: dict[str, Any]) -> list[str]:
    indent = element.get("indent")
    pad = "  " * indent if isinstance(indent, int) and 0 < indent < 10 else ""
    offset = element.get("offset")
    start = offset if isinstance(offset, int) and offset >= 0 else 0
    ordered = element.get("style") == "ordered"
    items = element.get("elements")
    return [
        f"{pad}{f'{start + number}.' if ordered else '-'} {_inline(item.get('elements'))}"
        for number, item in enumerate((i for i in (items if isinstance(items, list) else ()) if isinstance(i, dict)), 1)
    ]


def _inline(elements: object) -> str:
    """A section's elements as mrkdwn-like text, mentions and links in Slack's
    own syntax."""
    out: list[str] = []
    for element in elements if isinstance(elements, list) else ():
        if not isinstance(element, dict):
            continue
        kind = element.get("type")
        if kind == "text":
            out.append(payload_str(element.get("text")))
        elif kind == "link":
            url, label = payload_str(element.get("url")), payload_str(element.get("text"))
            out.append(_slack_link(url, label) if url and label else f"<{url}>" if url else label)
        elif kind == "user" and payload_str(element.get("user_id")):
            out.append(f"<@{element['user_id']}>")
        elif kind == "channel" and payload_str(element.get("channel_id")):
            out.append(f"<#{element['channel_id']}>")
        elif kind == "usergroup" and payload_str(element.get("usergroup_id")):
            out.append(f"<!subteam^{element['usergroup_id']}>")
        elif kind == "broadcast" and payload_str(element.get("range")):
            out.append(f"<!{element['range']}>")
        elif kind == "emoji" and payload_str(element.get("name")):
            out.append(f":{element['name']}:")
        elif kind == "date":
            out.append(payload_str(element.get("fallback")))
    return "".join(out)

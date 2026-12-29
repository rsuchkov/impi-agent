# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Inline Markdown as Slack rich text elements — for the cells of a table
block, which take ``rich_text`` rather than mrkdwn. Bold, italic, strike,
inline code, links (Markdown's and Slack's own ``<url|text>``) and mentions
(``<@U…>``) become styled elements; everything else is text as written.
"""

import re
from typing import Any

_TOKEN_RE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|~~(?P<strike>.+?)~~"
    r"|\[(?P<label>[^\][]*)\]\((?P<url>[^()\s]+)\)"
    r"|<(?P<surl>https?://[^|>\s]+)\|(?P<stext>[^>]+)>"
    r"|<(?P<bare>https?://[^|>\s]+)>"
    r"|<@(?P<user>[A-Z0-9]+)>"
    r"|(?<![\w*])\*(?P<italic>[^*\n]+?)\*(?!\w)"
    r"|(?<![\w])_(?P<uitalic>[^_\n]+?)_(?!\w)"
)


# What a link element may point at: anything else stays text, as mrkdwn shows
# it — Slack validates the element, and a refused message is an answer lost.
_LINK_RE = re.compile(r"^(https?://|mailto:)\S+$", re.IGNORECASE)
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")


def rich_text_elements(text: str) -> list[dict[str, Any]]:
    """The elements of one ``rich_text_section`` for ``text``."""
    elements: list[dict[str, Any]] = []
    at = 0
    for match in _TOKEN_RE.finditer(text):
        if match.start() > at:
            elements.append({"type": "text", "text": text[at:match.start()]})
        kind = match.lastgroup
        if (kind == "url" and not _LINK_RE.match(match.group("url"))) or (kind == "user" and not _USER_ID_RE.match(match.group("user"))):
            elements.append({"type": "text", "text": match.group(0)})
            at = match.end()
            continue
        if kind == "code":
            elements.append({"type": "text", "text": match.group("code"), "style": {"code": True}})
        elif kind == "bold":
            elements.append({"type": "text", "text": match.group("bold"), "style": {"bold": True}})
        elif kind == "strike":
            elements.append({"type": "text", "text": match.group("strike"), "style": {"strike": True}})
        elif kind in ("italic", "uitalic"):
            elements.append({"type": "text", "text": match.group(kind), "style": {"italic": True}})
        elif kind == "url":
            label = match.group("label")
            link: dict[str, Any] = {"type": "link", "url": match.group("url")}
            if label and label != match.group("url"):
                link["text"] = label
            elements.append(link)
        elif kind == "stext":
            elements.append({"type": "link", "url": match.group("surl"), "text": match.group("stext")})
        elif kind == "bare":
            elements.append({"type": "link", "url": match.group("bare")})
        elif kind == "user":
            elements.append({"type": "user", "user_id": match.group("user")})
        at = match.end()
    if at < len(text):
        elements.append({"type": "text", "text": text[at:]})
    return elements or [{"type": "text", "text": " "}]


def rich_text_cell(text: str, *, bold: bool = False) -> dict[str, Any]:
    """A table cell holding ``text`` as rich text; ``bold`` for a header."""
    elements = rich_text_elements(text)
    if bold:
        for element in elements:
            if element["type"] == "text":
                element["style"] = {**element.get("style", {}), "bold": True}
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}

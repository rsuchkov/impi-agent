# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a chat message says in words, put together from its parts: what the
two chat adapters share when a message carries more than its text.

A bot's message often keeps its answer outside the text — in blocks, in the
attachments an integration posts — while the text is only what a
notification shows ("Hello! … has some results for you!"). Whoever reads the
message back (the history a turn is given, a tool that reads one message)
needs those parts too, and needs each thing said once. The platform's shapes
are the adapters'; this module holds the rule that joins the parts, and the
legacy attachment, which both platforms take in the same shape.
"""

import html
import re
from collections.abc import Callable, Iterable

# A link as Slack writes one (``<url|label>``) and as Markdown does
# (``[label](url)``): compared by the label a reader sees, so a part written
# with links and a text written without them still match.
_SLACK_LINK_RE = re.compile(r"<[^<>|\s]+\|([^<>]*)>")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]\n]*)\]\([^()\s]*\)")
# A word: letters and digits. Not ``\w``, whose underscore is mrkdwn's italics.
_WORD_RE = re.compile(r"[^\W_]+")


def _words(text: str) -> str:
    """The words a reader sees in ``text``, casefolded, one space apart —
    the markup (bold, italics, a link's address, Slack's ``&amp;``) left out."""
    seen = html.unescape(_MARKDOWN_LINK_RE.sub(r" \1 ", _SLACK_LINK_RE.sub(r" \1 ", text)))
    return " ".join(_WORD_RE.findall(seen.casefold()))


def _holds(whole: str, words: str) -> bool:
    """Whether ``words`` (as ``_words`` gives them) stand in ``whole``'s words
    together and in order. Nothing to say is always held."""
    return not words or f" {words} " in f" {whole} "


def joined_parts(text: str, parts: Iterable[str]) -> str:
    """``text``, then each part that says what neither it nor a part before
    has said, one to a line. A part whose words are already there is left
    out; a part that holds all of ``text``'s words takes its place — the
    text was its short form. Compared by words, written as given: the
    platform's markup stays as it is."""
    kept: list[str] = [text] if text.strip() else []
    kept_words = [_words(text)] if kept else []
    text_kept = bool(kept)
    for part in parts:
        part = part.strip()
        words = _words(part)
        if not part or any(_holds(said, words) for said in kept_words):
            continue
        if text_kept and _holds(words, kept_words[0]):
            kept[0], kept_words[0] = part, words
            text_kept = False
            continue
        kept.append(part)
        kept_words.append(words)
    return "\n".join(kept)


def payload_str(value: object) -> str:
    """A payload's string, or "" for anything else — a payload is read, never
    trusted to have the shape the documentation gives it."""
    return value if isinstance(value, str) else ""


def _field_text(field: object) -> str:
    """One field of an attachment: ``title: value``, or whichever it has. A
    value may be a number (Mattermost takes any JSON)."""
    if not isinstance(field, dict):
        return ""
    title = payload_str(field.get("title")).strip()
    value = field.get("value")
    shown = str(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""
    shown = shown.strip()
    return f"{title}: {shown}" if title and shown else title or shown


def attachment_parts(
    attachment: object, *, link: Callable[[str, str], str], blocks: Iterable[str] = ()
) -> list[str]:
    """What a legacy message attachment says: its pretext, its title (as
    ``link(url, title)`` when it has a link), its text, its fields and the
    ``blocks`` the adapter read out of it — or, when it says none of that,
    its fallback."""
    if not isinstance(attachment, dict):
        return []
    title = payload_str(attachment.get("title"))
    url = payload_str(attachment.get("title_link"))
    fields = attachment.get("fields")
    parts = [
        payload_str(attachment.get("pretext")),
        link(url, title) if title.strip() and url.strip() else title,
        payload_str(attachment.get("text")),
        *(_field_text(field) for field in (fields if isinstance(fields, list) else ())),
        *blocks,
    ]
    said = [part for part in parts if part.strip()]
    if said:
        return said
    fallback = payload_str(attachment.get("fallback"))
    return [fallback] if fallback.strip() else []

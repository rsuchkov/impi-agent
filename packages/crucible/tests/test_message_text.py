# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a chat message says in words: Slack's text, blocks and legacy
attachments (message_text), Mattermost's message and props.attachments
(post_text), and the rule that joins the parts (joined_parts)."""

import pytest

from crucible.gateways.mattermost import post_text
from crucible.gateways.message_parts import joined_parts
from crucible.gateways.slack import message_text

# A bot's answer the way a search assistant posts it: the text is only the
# line a notification shows; the answer, the references and the feedback
# buttons are blocks.
GREETING = "Hello! Onyx has some results for you!"
ONYX_ANSWER = {
    "type": "message",
    "subtype": "bot_message",
    "bot_id": "BONYX",
    "ts": "1765700000.000200",
    "thread_ts": "1765700000.000100",
    "text": GREETING,
    "blocks": [
        {
            "type": "section",
            "block_id": "answer",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "To rotate the VPN certificate:\n"
                    "• Open the *admin console* and go to Certificates\n"
                    "• Click _Renew_ and download the new bundle\n"
                    "• Restart the gateway with `systemctl restart vpn-gw`"
                ),
            },
        },
        {"type": "divider"},
        {"type": "header", "text": {"type": "plain_text", "text": "Reference Documents", "emoji": True}},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*<https://wiki.example.com/vpn/renew|VPN certificate renewal>*\n>Certificates expire every 90 days.",
            },
        },
        {
            "type": "context",
            "elements": [
                {"type": "image", "image_url": "https://cdn.example.com/confluence.png", "alt_text": "Confluence"},
                {"type": "mrkdwn", "text": "Updated 3 days ago"},
                {"type": "plain_text", "text": "by Ops"},
            ],
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*<https://wiki.example.com/vpn/gw|Gateway runbook>*"},
        },
        {
            "type": "actions",
            "elements": [
                {"type": "button", "action_id": "feedback-like", "text": {"type": "plain_text", "text": "👍"}},
                {"type": "button", "action_id": "feedback-dislike", "text": {"type": "plain_text", "text": "👎"}},
            ],
        },
    ],
}


def test_a_bots_answer_in_blocks_follows_its_notification_line() -> None:
    text = message_text(ONYX_ANSWER)
    lines = text.split("\n")
    assert lines[0] == GREETING
    assert "Restart the gateway with `systemctl restart vpn-gw`" in text
    # In block order, Slack's syntax as written.
    assert text.index("To rotate the VPN") < text.index("Reference Documents") < text.index("Gateway runbook")
    assert "*<https://wiki.example.com/vpn/renew|VPN certificate renewal>*" in text
    assert "Updated 3 days ago by Ops" in text
    # Buttons and dividers say nothing; a context's picture is an icon.
    assert "👍" not in text and "Confluence" not in text and "feedback" not in text


def test_a_section_s_fields_are_read_one_by_one() -> None:
    message = {
        "text": "New incident",
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*New incident* INC-42"},
                "fields": [
                    {"type": "mrkdwn", "text": "*Priority:*\nP1"},
                    {"type": "mrkdwn", "text": "*Owner:*\n<@U123>"},
                    "not a text object",
                    {"type": "mrkdwn"},
                ],
            }
        ],
    }
    # The section holds all the text says, so it stands in the text's place.
    assert message_text(message) == "*New incident* INC-42\n*Priority:*\nP1\n*Owner:*\n<@U123>"


def test_a_picture_says_its_alt_text_and_a_markdown_block_its_text() -> None:
    message = {
        "text": "",
        "blocks": [
            {"type": "image", "image_url": "https://x.example.com/c.png", "alt_text": "latency chart, p99 at 340 ms"},
            {"type": "image", "image_url": "https://x.example.com/d.png"},
            {"type": "markdown", "text": "**Summary:** latency is up 20%"},
        ],
    }
    assert message_text(message) == "(image: latency chart, p99 at 340 ms)\n**Summary:** latency is up 20%"


def test_rich_text_is_read_only_where_there_is_no_text() -> None:
    rich = {
        "type": "rich_text",
        "elements": [
            {
                "type": "rich_text_section",
                "elements": [
                    {"type": "text", "text": "Deploy "},
                    {"type": "link", "url": "https://ci.example.com/42", "text": "build 42"},
                    {"type": "text", "text": " for "},
                    {"type": "user", "user_id": "U77"},
                    {"type": "emoji", "name": "rocket"},
                ],
            },
            {
                "type": "rich_text_list",
                "style": "ordered",
                "elements": [
                    {"type": "rich_text_section", "elements": [{"type": "text", "text": "build"}]},
                    {"type": "rich_text_section", "elements": [{"type": "text", "text": "ship"}]},
                ],
            },
            {"type": "rich_text_preformatted", "elements": [{"type": "text", "text": "make ship"}]},
            {"type": "rich_text_quote", "elements": [{"type": "text", "text": "careful"}]},
            {"type": "rich_text_section", "elements": [{"type": "channel", "channel_id": "C5"}, {"type": "broadcast", "range": "here"}]},
        ],
    }
    assert message_text({"blocks": [rich]}) == (
        "Deploy <https://ci.example.com/42|build 42> for <@U77>:rocket:\n"
        "1. build\n2. ship\n"
        "```\nmake ship\n```\n"
        "> careful\n"
        "<#C5><!here>"
    )


def test_a_persons_message_is_its_text_as_written() -> None:
    # Their rich_text repeats the text; their message reads as it did before.
    text = "  <@UBOT> can you check *this* <https://x.example.com|link>?\n\nthanks  "
    message = {
        "type": "message",
        "user": "UHUMAN",
        "text": text,
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "user", "user_id": "UBOT"},
                            {"type": "text", "text": " can you check "},
                            {"type": "text", "text": "this", "style": {"bold": True}},
                            {"type": "text", "text": " "},
                            {"type": "link", "url": "https://x.example.com", "text": "link"},
                            {"type": "text", "text": "?\n\nthanks"},
                        ],
                    }
                ],
            }
        ],
    }
    assert message_text(message) == text


def test_a_message_with_text_never_reads_its_rich_text() -> None:
    message = {
        "text": "the words",
        "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "other words"}]}]}],
    }
    assert message_text(message) == "the words"


def test_legacy_attachments_say_pretext_title_text_and_fields_else_fallback() -> None:
    message = {
        "text": "",
        "attachments": [
            {
                "fallback": "PROJ-7 moved to Done",
                "pretext": "Issue updated",
                "title": "PROJ-7 Login fails on Safari",
                "title_link": "https://jira.example.com/browse/PROJ-7",
                "text": "Status changed from In Review to Done",
                "fields": [
                    {"title": "Assignee", "value": "alice", "short": True},
                    {"title": "Points", "value": 3, "short": True},
                    {"title": "", "value": "no title"},
                    {"value": True},
                    "junk",
                ],
            },
            {"fallback": "Build #12 passed", "color": "good"},
            {"color": "danger"},
        ],
    }
    assert message_text(message) == (
        "Issue updated\n"
        "<https://jira.example.com/browse/PROJ-7|PROJ-7 Login fails on Safari>\n"
        "Status changed from In Review to Done\n"
        "Assignee: alice\nPoints: 3\nno title\n"
        "Build #12 passed"
    )


def test_an_attachment_s_blocks_are_read_and_a_link_preview_is_not() -> None:
    message = {
        "text": "see https://github.com/example/repo",
        "attachments": [
            {
                "from_url": "https://github.com/example/repo",
                "title": "GitHub - example/repo",
                "text": "A repository description",
            },
            {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Pipeline *green*"}}]},
        ],
    }
    assert message_text(message) == "see https://github.com/example/repo\nPipeline *green*"


def test_a_part_the_text_already_says_is_not_repeated() -> None:
    # Words compared, markup aside: bold, a link's address, spacing.
    message = {
        "text": "Deploy of api finished: see the log",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Deploy of api*   finished"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "see the <https://ci/1|log>"}]},
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Deploy of api* finished"}},
        ],
    }
    assert message_text(message) == "Deploy of api finished: see the log"


def test_malformed_payloads_never_raise() -> None:
    for message in (
        {},
        {"text": None, "blocks": "nope", "attachments": {"a": 1}},
        {"blocks": [None, 3, "x", {"type": "section"}, {"type": "section", "text": "plain string", "fields": "x"}]},
        {"blocks": [{"type": "context", "elements": None}, {"type": "header", "text": {"text": 5}}]},
        {"blocks": [{"type": "rich_text", "elements": [None, {"type": "rich_text_list", "elements": [None, {"elements": None}]}]}]},
        {"blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [{"type": "link"}, {"type": "user"}]}]}]},
        {"attachments": [None, {"fields": [None, {}]}, {"title": "t", "title_link": 7}]},
    ):
        assert isinstance(message_text(message), str)
    assert message_text("not a message") == ""  # type: ignore[arg-type]


# --- Mattermost --------------------------------------------------------------


def test_a_mattermost_post_says_its_message_then_its_attachments() -> None:
    post = {
        "id": "p1",
        "type": "slack_attachment",
        "message": "",
        "props": {
            "attachments": [
                {
                    "fallback": "Merge request !12 opened",
                    "pretext": "alice opened a merge request",
                    "title": "!12 Fix the login redirect",
                    "title_link": "https://gitlab.example.com/x/-/merge_requests/12",
                    "text": "Closes #40",
                    "fields": [{"title": "Target", "value": "main", "short": True}],
                    "actions": [{"id": "approve", "name": "Approve"}],
                },
                {"fallback": "Pipeline passed"},
            ]
        },
    }
    assert post_text(post) == (
        "alice opened a merge request\n"
        "[!12 Fix the login redirect](https://gitlab.example.com/x/-/merge_requests/12)\n"
        "Closes #40\nTarget: main\nPipeline passed"
    )
    assert post_text({"message": "just words", "props": {"attachments": "junk"}}) == "just words"
    assert post_text({"message": "x", "props": None}) == "x"
    assert post_text(None) == ""  # type: ignore[arg-type]


# --- the rule ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "parts", "expected"),
    [
        ("", [], ""),
        ("   ", ["  "], ""),
        ("hi", [], "hi"),
        # A part holding all the text's words takes its place, first.
        ("New issue PROJ-1", ["header", "*New issue* <https://j/1|PROJ-1>: Fix login"], "*New issue* <https://j/1|PROJ-1>: Fix login\nheader"),
        # Words in order and together: the same words elsewhere are not held.
        ("api deploy", ["deploy api"], "api deploy\ndeploy api"),
        # A part a part before already said is said once.
        ("", ["Alpha beta", "alpha  BETA", "beta"], "Alpha beta"),
        # Nothing but punctuation says nothing.
        ("hi", ["—", "…"], "hi"),
        # mrkdwn's underscore is italics, not part of a word.
        ("Renew now", ["_Renew_ now"], "Renew now"),
        # Slack escapes its text; the words are the same.
        ("Q&amp;A at 5", ["Q&A at 5"], "Q&amp;A at 5"),
    ],
)
def test_joined_parts(text: str, parts: list[str], expected: str) -> None:
    assert joined_parts(text, parts) == expected

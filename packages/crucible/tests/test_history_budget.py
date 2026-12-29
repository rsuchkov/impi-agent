# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The history's budget: one message cut past a limit, and the newest
messages that fit, the oldest of them cut to what is left."""

from crucible.history_budget import CUT_MIN_CHARS, cut_message, fit_newest


def _line(text: str, limit: int) -> str:
    return f"> {cut_message(text, limit)}"


def test_a_message_within_its_limit_is_whole_and_past_it_says_what_is_not_shown() -> None:
    assert cut_message("abc", 3) == "abc"
    assert cut_message("abcd  ef", 6) == "abcd [… 4 more characters not shown]"
    assert cut_message("   tail", 2) == "[… 7 more characters not shown]"
    assert cut_message("abcdef", 3, lambda left: f"<{left}>") == "abc <3>"


def test_lines_that_fill_the_budget_exactly_are_all_kept() -> None:
    items = ["a" * 8, "b" * 8]  # "> " + 8 + a newline = 11 each
    assert fit_newest(items, _line, budget=22, item_max=100) == [f"> {'a' * 8}", f"> {'b' * 8}"]
    assert fit_newest(items, _line, budget=21, item_max=100) == [f"> {'b' * 8}"]  # no room to cut to


def test_the_newest_that_does_not_fit_is_cut_to_the_room_left_and_older_ones_go() -> None:
    old, long, new = "o" * 50, "l" * 1000, "n" * 10
    lines = fit_newest([old, long, new], _line, budget=400, item_max=600)
    assert lines[1] == f"> {new}" and len(lines) == 2
    assert sum(len(line) + 1 for line in lines) == 400
    assert lines[0].startswith(f"> {'l' * CUT_MIN_CHARS}") and lines[0].endswith("more characters not shown]")

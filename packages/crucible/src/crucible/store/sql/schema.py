# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The relational inventory's tables: one ``MetaData`` every facet adds its own
tables to, and the column shapes they share.

The shapes are chosen for the strictest of the databases this runs on. MySQL
indexes no unbounded text, so anything a key, an index or a uniqueness rule
covers is a bounded ``KEY`` (191 characters: an index on utf8mb4 stays within
its limit) or an ``ISO`` time; free text is ``LONG_TEXT`` and covered by
nothing. Times are the store's ISO strings (``crucible.store.clock``), which
order as text on every database — no driver's notion of a timestamp gets a say.

A column a later version added has a server default, so a version that came
before revisions — which inserts by its own column list — still writes on an
adopted file. A version that knows fewer revisions refuses the tables a newer
one moved (``migrate.move_to``) rather than write to them. On a ``LONG_TEXT`` column the default is an
expression, ``text("('')")``: the only way MySQL (8.0.13 and later) takes one
there.
"""

from sqlalchemy import MetaData, String, Text
from sqlalchemy.dialects import mysql

metadata = MetaData()

KEY_LENGTH = 191
# MySQL compares text without regard to case or accents unless told otherwise:
# two tokens that differ by a capital would be one key. utf8mb4_0900_bin
# compares bytes and pads nothing — what SQLite and PostgreSQL do already.
_EXACT = "utf8mb4_0900_bin"


def _exact(column_type: String, mysql_type: String) -> String:
    return column_type.with_variant(mysql_type, "mysql")  # type: ignore[return-value]


# A name, an id, a token: anything an index or a key covers.
KEY = _exact(String(KEY_LENGTH), mysql.VARCHAR(KEY_LENGTH, collation=_EXACT))
# A store time: ISO 8601 UTC, ordered as text.
ISO = _exact(String(40), mysql.VARCHAR(40, collation=_EXACT))
# A short closed word — a state, a kind, an outcome.
WORD = _exact(String(32), mysql.VARCHAR(32, collation=_EXACT))
# Free text: a prompt, a spec, a JSON document kept as text. MEDIUMTEXT on
# MySQL, whose TEXT stops at 64 KB.
LONG_TEXT = _exact(Text(), mysql.MEDIUMTEXT(collation=_EXACT))

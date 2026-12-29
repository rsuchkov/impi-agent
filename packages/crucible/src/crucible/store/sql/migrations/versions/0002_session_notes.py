# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A conversation's session note on its record: three columns on ``sessions``
— the id the runtime resumes the conversation's session by, the session mode
a client chose for it, and when the id was last noted
(``crucible.ports.agent.session_notes``). Empty on every row already there:
a conversation whose runtime kept that note in a file of its own starts a
fresh session of the runtime once, its history in the chat still told.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# The column shape as it was at this revision (crucible.store.sql.schema).
_EXACT = "utf8mb4_0900_bin"
LONG_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(collation=_EXACT), "mysql")

COLUMNS = ("resume_id", "session_mode", "resume_noted_at")


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column("sessions", sa.Column(name, LONG_TEXT, nullable=False, server_default=sa.text("('')")))


def downgrade() -> None:
    for name in reversed(COLUMNS):
        op.drop_column("sessions", name)

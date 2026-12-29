# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a person chose on a card's fields, on the window they opened with it:
one column on ``approval_grants`` (``ports.card_inputs``) — the answers as
JSON, which every call under the window runs with. Empty on every row already
there: those windows were opened on cards without fields.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

# The column shape as it was at this revision (crucible.store.sql.schema).
_EXACT = "utf8mb4_0900_bin"
LONG_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(collation=_EXACT), "mysql")


def upgrade() -> None:
    op.add_column("approval_grants", sa.Column("answers", LONG_TEXT, nullable=False, server_default=sa.text("('')")))


def downgrade() -> None:
    op.drop_column("approval_grants", "answers")

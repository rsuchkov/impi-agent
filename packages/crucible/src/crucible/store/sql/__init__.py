# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The relational backend: the inventory on SQLite, PostgreSQL or MySQL through
SQLAlchemy Core, one implementation for all three. One module per port facet,
the same layout as ``store/mongo/``."""

from crucible.store.sql.dialect import sqlite_url
from crucible.store.sql.store import SqlStore

__all__ = ["SqlStore", "sqlite_url"]

"""The relational backend: the inventory on SQLite, PostgreSQL or MySQL through
SQLAlchemy Core, one implementation for all three. One module per port facet,
the same layout as ``store/mongo/``."""

from crucible.store.sql.dialect import sqlite_url
from crucible.store.sql.store import SqlStore

__all__ = ["SqlStore", "sqlite_url"]

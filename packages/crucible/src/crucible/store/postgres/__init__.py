"""The PostgreSQL implementation of the store port.

Imported only when a deployment asks for it — see the factory in
``crucible.store`` — so the ``asyncpg`` dependency stays optional for everyone
who runs on the default SQLite.
"""

from crucible.store.postgres.sessions import PostgresSessionStore

__all__ = ["PostgresSessionStore"]

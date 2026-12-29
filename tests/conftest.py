"""Fixtures of the application's tests. What they share with the library's
tests comes from ``crucible.testing``."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from crucible.store.base import Store
from crucible.store.sql import SqlStore, sqlite_url


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    """An open store on a file of the test's own, its tables made, closed
    afterwards."""
    opened = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    await opened.migrate_schema()
    try:
        yield opened
    finally:
        await opened.close()

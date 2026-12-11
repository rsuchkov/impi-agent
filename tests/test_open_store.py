"""The store factory (crucible/store/__init__.py): what a deployment's settings
turn into, and the sentences it fails with at composition.

None of these needs a server or an optional package — every refusal here comes
before the backend's import, which is the point of making it at composition.
"""

from pathlib import Path

import pytest

from crucible.store import STORE_BACKENDS, open_store
from crucible.store.sqlite import SqliteSessionStore


def test_sqlite_needs_no_url_and_ignores_a_prefix(tmp_path: Path) -> None:
    store = open_store("sqlite", name=tmp_path / "db.sqlite", prefix="a_")
    assert isinstance(store, SqliteSessionStore)


def test_an_unknown_backend_names_the_ones_there_are() -> None:
    with pytest.raises(ValueError, match="unknown store backend 'redis'") as caught:
        open_store("redis", name="inventory", url="redis://localhost")
    assert all(name in str(caught.value) for name in STORE_BACKENDS)


@pytest.mark.parametrize("backend", ["mongo", "postgres"])
def test_a_server_backend_without_a_url_says_which_setting(backend: str) -> None:
    with pytest.raises(ValueError, match=rf"^the {backend} store backend needs a connection URL \(DB_URL\)$"):
        open_store(backend, name="inventory")


def test_a_bad_mongo_prefix_is_refused_before_the_driver_is_imported() -> None:
    with pytest.raises(ValueError, match="DB_COLLECTION_PREFIX"):
        open_store("mongo", name="inventory", url="mongodb://localhost:1", prefix="a.b")


def test_postgres_refuses_a_prefix_and_says_what_isolates_an_engine_instead() -> None:
    with pytest.raises(ValueError, match="not supported on the postgres store backend yet") as caught:
        open_store("postgres", name="inventory", url="postgresql://localhost:1", prefix="engine_")
    assert "search_path" in str(caught.value) and "DB_NAME" in str(caught.value)

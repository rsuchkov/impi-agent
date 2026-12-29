# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings of what the engine keeps: the inventory's backend, where
people's files live on disk and how large they may be, and after how long a
conversation, what it left and what it cost are forgotten. Where conversation memory lives
is the runtime's part: the runtime writes it.
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar, Self

from pydantic import AliasChoices, Field, model_validator

from crucible.config.base import SettingsPart

# The backend names, spelled out rather than imported. `crucible.store` owns the
# vocabulary and is the thing that rejects an unknown one; configuration sits
# BELOW the store — a tool reads settings, and a tool may not reach the store —
# so the literal is repeated here instead of the layering being bent to save it.
_SQLITE = "sqlite"


class StoragePart(SettingsPart):
    """The store, attachments and retention."""

    # What this application calls its inventory when the deployment does not
    # name one. ONE name, not one per backend: the `.db` suffix and the data_dir
    # it sits in are SQLite's business, not the application's, so a subclass
    # names itself once and gets `{data_dir}/<name>.db` on a file backend and a
    # database of the same name on a server one.
    STORE_NAME: ClassVar[str] = "agent"

    # The inventory, said the way a database is usually said: what KIND, which
    # ONE, and WHERE. What `db_name` means follows from the kind — a file path
    # on SQLite, a database name on MongoDB — and `db_url` is where the server
    # is, so it is empty for the backend that has none. Anything else a backend
    # needs goes in the URL, which is where a connection string already carries
    # replica sets, TLS and credentials.
    #
    # "sqlite" is a file under data_dir; "sql" puts the same relational store
    # on a PostgreSQL or MySQL server DB_URL names with its driver
    # (postgresql+asyncpg://…, mysql+asyncmy://…, the driver from the
    # postgres/mysql extra); "mongo" puts the inventory in MongoDB. A server is
    # what a deployment wants when the process should not own state it cannot
    # lose — several replicas, or a pod that can be rescheduled. Note what this does NOT externalise:
    # conversation memory is the runtime's own session files, so a stateless
    # engine still needs those to live somewhere. See docs/storage.md.
    store_backend: str = _SQLITE
    # DB_PATH is the name this had when SQLite was the only option; it still
    # works, so a deployment that set it keeps opening the same file.
    db_name: str = Field(default="", validation_alias=AliasChoices("DB_NAME", "DB_PATH"))
    db_url: str = ""
    # On mongo, a prefix for every collection name — for a database shared
    # with another engine or with an application's own collections. Empty keeps
    # the plain names, so an existing deployment is untouched; a file ignores
    # it, and sql refuses it (a database or schema of its own instead).
    db_collection_prefix: str = ""

    @property
    def resolved_db_name(self) -> str | Path:
        """Which inventory to open: a path on SQLite, a database name on Mongo.

        Unset, the application's own STORE_NAME answers for both — under
        data_dir and with a suffix for the file, bare for the database.
        """
        if self.db_name:
            return Path(self.db_name) if self.store_backend == _SQLITE else self.db_name
        if self.store_backend == _SQLITE:
            return Path(self.data_dir) / f"{self.STORE_NAME}.db"
        return self.STORE_NAME

    # -- how long things are remembered --------------------------------------------

    # Forget a conversation nobody has touched for this many days: its record,
    # the runtime's files for it and the files it received, at startup. 0 =
    # never — memory is kept until somebody deletes it, which is what it always was.
    session_retention_days: int = 0

    # How long the engine remembers having answered a message, so a redelivery
    # (a reconnect replaying recent posts) is not answered twice. Days; a replay
    # arrives within minutes, so this is generous. 0 = keep forever.
    processed_posts_retention_days: int = 7

    # The ledger of what turns cost (the budgets read today's rows): rows older
    # than this many days go at startup; 0 keeps every one.
    usage_retention_days: int = 90

    # -- files ---------------------------------------------------------------------

    # Files people attach in chat, and files agents send back. Off = attachments
    # are ignored on the way in and no agent gets the send-a-file tool.
    attachments_enabled: bool = True
    attachments_dir: str = ""  # default: {data_dir}/attachments
    # Where the directories agents share live (runtime.shared_dirs names
    # them): one root, a directory per name. Default: {data_dir}/shared.
    shared_dirs_root: str = ""
    attachment_max_mb: float = 20.0  # per file, both directions
    # What one conversation may hold in all, the agent's own files included;
    # past it the oldest files go to make room. 0 = no cap.
    attachment_conversation_max_mb: float = 200.0
    # Days since the conversation's last activity after which its files go,
    # record and all (crucible.attachment_retention). 0 = keep forever.
    attachment_retention_days: int = 14

    @model_validator(mode="after")
    def _a_conversation_holds_at_least_one_file(self) -> Self:
        cap = self.attachment_conversation_max_mb
        if cap < 0 or 0 < cap < self.attachment_max_mb:
            raise ValueError(
                f"ATTACHMENT_CONVERSATION_MAX_MB ({cap:g}) must be 0 (no cap) or at least "
                f"ATTACHMENT_MAX_MB ({self.attachment_max_mb:g}): a conversation has to hold the one file "
                "it just received"
            )
        return self

    @property
    def attachment_max_bytes(self) -> int:
        return int(self.attachment_max_mb * 1024 * 1024)

    @property
    def attachment_conversation_max_bytes(self) -> int:
        return int(self.attachment_conversation_max_mb * 1024 * 1024)

    @property
    def resolved_shared_dirs_root(self) -> Path:
        """Where the directories agents share live: one per name under it. An
        absolute path: it is handed to processes whose working directory is
        not this one, and named to the kernel."""
        root = Path(self.shared_dirs_root) if self.shared_dirs_root else Path(self.data_dir) / "shared"
        return root.resolve()

    @property
    def resolved_attachments_dir(self) -> Path:
        """Where incoming files land. Under data_dir by default, so a deployment
        keeps them in the same volume as the rest of the engine's state."""
        if self.attachments_dir:
            return Path(self.attachments_dir)
        return Path(self.data_dir) / "attachments"

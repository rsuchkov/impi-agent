# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The OwedNoticeStore facet of the MongoDB backend: one document per notice a
conversation is owed, said while no turn of it ran."""

from __future__ import annotations

from crucible.ports.owed_notices import OwedNotice
from crucible.store.mongo.base import OWED_NOTICES, MongoBase, from_doc, to_doc


class MongoOwedNoticeMixin(MongoBase):
    async def owe_notice(self, record: OwedNotice) -> None:
        db = await self._ready()
        await db[OWED_NOTICES].insert_one(to_doc(record))

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        db = await self._ready()
        cursor = db[OWED_NOTICES].find(
            {"conversation": conversation, "owner": {"$in": [owner, ""]}}
        ).sort([("owed_at", 1), ("_id", 1)])
        return [from_doc(OwedNotice, doc) async for doc in cursor]

    async def settle_notices(self, conversation: str, owner: str) -> None:
        db = await self._ready()
        await db[OWED_NOTICES].delete_many({"conversation": conversation, "owner": {"$in": [owner, ""]}})

    async def drop_notices_before(self, owed_at: str) -> int:
        db = await self._ready()
        result = await db[OWED_NOTICES].delete_many({"owed_at": {"$lt": owed_at}})
        return result.deleted_count

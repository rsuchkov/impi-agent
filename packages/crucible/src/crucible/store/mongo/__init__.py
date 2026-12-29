# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The MongoDB implementation of the store port.

Imported only when a deployment asks for it — see the factory in
``crucible.store`` — so the ``pymongo`` dependency stays optional for everyone
who runs on the default SQLite.
"""

from crucible.store.mongo.sessions import MongoSessionStore

__all__ = ["MongoSessionStore"]

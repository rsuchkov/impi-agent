# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Errors raised while loading or composing agent profiles — shared by every
profile store so a caller (e.g. the reloader) catches one type."""


class ProfileError(Exception):
    """A profile source is malformed (e.g. bad agent.yaml), or a requested agent
    is missing / duplicated across sources."""

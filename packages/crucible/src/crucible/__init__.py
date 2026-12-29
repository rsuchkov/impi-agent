# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""crucible — a reusable engine for chat agents: the runtime drivers and what
they share, profile loading, chat gateways (Mattermost, Slack), the typed-tool
framework and the interactivity/confirmation machinery. Applications compose
these ports into a bot."""

from importlib import metadata


def _installed_version() -> str:
    # The one place the number lives is the package metadata the release script
    # stamps; a copy here would be the one that drifts.
    try:
        return metadata.version("crucible-kit")
    except metadata.PackageNotFoundError:  # a source tree nothing installed
        return "0+unknown"


__version__ = _installed_version()

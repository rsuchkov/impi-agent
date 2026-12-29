# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the ACP SDK logs that is no error of the engine's, kept out of the log."""

import logging

from acp import RequestError

logger = logging.getLogger(__name__)

# JSON-RPC's code for a method nobody handles.
ERROR_METHOD_NOT_FOUND = -32601


# The SDK's logger, and the function on it that runs a notification's handler:
# what tells its record of a notification nobody handles from every other.
SDK_CONNECTION_LOGGER = "acp.connection"
_SDK_NOTIFICATION_RUNNER = "_run_notification"


class _UnhandledNotificationFilter(logging.Filter):
    """A notification of the runtime's own that the engine has no handler for
    (a quota update, say) is one JSON-RPC lets a client ignore; the SDK logs
    each as an error with a traceback, every turn. Those records go — told by
    where they were logged (the SDK's notification runner) and what failed
    (a method-not-found ``RequestError``), not by the message's words — and
    the method is noted at debug instead. Every other record passes."""

    def filter(self, record: logging.LogRecord) -> bool:
        failure = record.exc_info[1] if record.exc_info else None
        if (
            record.funcName == _SDK_NOTIFICATION_RUNNER
            and isinstance(failure, RequestError)
            and failure.code == ERROR_METHOD_NOT_FOUND
        ):
            logger.debug("a notification with no handler here, ignored: %s", record.args)
            return False
        return True


def quiet_unhandled_notifications() -> None:
    """Drop the SDK's error records of notifications the engine has no handler
    for (``_UnhandledNotificationFilter``) — installed once on its logger, by
    the first runtime built, however many are."""
    sdk = logging.getLogger(SDK_CONNECTION_LOGGER)
    if not any(isinstance(installed, _UnhandledNotificationFilter) for installed in sdk.filters):
        sdk.addFilter(_UnhandledNotificationFilter())

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One agent's Mattermost handle, built for ``GatewayFactory`` — which loads
this module only when an agent is given the Mattermost gateway, so the driver
library (``crucible-kit[mattermost]``) is imported by nobody else."""

from mattermostautodriver import AsyncTypedDriver

from crucible.gateways.handle import (
    GatewayConfig,
    GatewayHandle,
    PlatformCollaborators,
    needs_http_receiver,
)
from crucible.gateways.mattermost.client import MattermostChatClient
from crucible.gateways.mattermost.gateway import MattermostGateway
from crucible.gateways.mattermost.options import driver_options
from crucible.ports.chat.flow import MessageSink
from crucible.ports.chat.gateway import DM_REPLIES_THREAD, Gateway
from crucible.tools.base import CAP_EPHEMERAL


def gateway_handle(agent: str, config: GatewayConfig, collaborators: PlatformCollaborators) -> GatewayHandle:
    driver = AsyncTypedDriver(driver_options(config.mattermost_url, config.mm_token))
    chat = MattermostChatClient(driver, max_post_chars=config.max_post_chars)
    dm_thread = config.dm_replies == DM_REPLIES_THREAD

    def create_gateway(sink: MessageSink) -> Gateway:
        return MattermostGateway(
            driver, sink, chat,
            agent=agent,
            dispatcher=collaborators.dispatcher,
            directory=collaborators.directory, loop_guard=collaborators.loop_guard,
            reply_to_agents=config.reply_to_agents,
            attachments=collaborators.attachments, keying=collaborators.keying,
            reaction_commands=config.reaction_commands,
            dm_thread=dm_thread,
        )

    return GatewayHandle(
        chat=chat, admin=chat, create_gateway=create_gateway,
        prompt_hint="", needs_http_receiver=needs_http_receiver(config.kind),
        caps=frozenset({CAP_EPHEMERAL}),
    )

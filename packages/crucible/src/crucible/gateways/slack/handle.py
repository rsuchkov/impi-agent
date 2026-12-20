"""One agent's Slack handle, built for ``GatewayFactory`` — which loads this
module only when an agent is given the Slack gateway, so Bolt and the SDK
(``crucible[slack]``) are imported by nobody else."""

import logging

from slack_bolt.async_app import AsyncApp

from crucible.gateways.handle import (
    GatewayConfig,
    GatewayHandle,
    PlatformCollaborators,
    needs_http_receiver,
)
from crucible.gateways.slack import PROMPT_HINT
from crucible.gateways.slack.client import SlackChatClient
from crucible.gateways.slack.gateway import SlackGateway
from crucible.gateways.slack.reply import REPLY_TEXT
from crucible.ports.chat.flow import MessageSink
from crucible.ports.chat.gateway import DM_REPLIES_THREAD, Gateway
from crucible.tools.base import CAP_EPHEMERAL

logger = logging.getLogger(__name__)


def gateway_handle(agent: str, config: GatewayConfig, collaborators: PlatformCollaborators) -> GatewayHandle:
    app = collaborators.slack_apps.get(agent) or AsyncApp(token=config.slack_bot_token)
    if config.slack_reply_format == REPLY_TEXT:
        logger.warning(
            "agent %s: SLACK_REPLY_FORMAT=text posts replies the way before blocks; the setting is "
            "deprecated and goes in a later release", agent,
        )
    chat = SlackChatClient(
        app.client, max_post_chars=config.max_post_chars, agent_sessions=config.slack_agent_sessions,
        reply_format=config.slack_reply_format,
    )

    def create_gateway(sink: MessageSink) -> Gateway:
        return SlackGateway(
            app, config.slack_app_token, sink, chat,
            agent=agent, poster=chat, dispatcher=collaborators.dispatcher,
            directory=collaborators.directory, loop_guard=collaborators.loop_guard,
            reply_to_agents=config.reply_to_agents,
            command_prefix=config.slack_command_prefix,
            attachments=collaborators.attachments, keying=collaborators.keying,
            reaction_commands=config.reaction_commands, home=collaborators.slack_home,
            dm_thread=config.dm_replies == DM_REPLIES_THREAD,
        )

    return GatewayHandle(
        chat=chat, admin=chat, create_gateway=create_gateway,
        prompt_hint=PROMPT_HINT, needs_http_receiver=needs_http_receiver(config.kind),
        caps=frozenset({CAP_EPHEMERAL}),
    )

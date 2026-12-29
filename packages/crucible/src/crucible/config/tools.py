# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings of what an agent acts through: the tool server and its
confirmation windows, the model proxy, the MCP servers, the receiver of
widget callbacks and the record of a turn's calls — with the grouped views
the engine reads them by (``Settings.tools``, ``.integrations``).
"""

from __future__ import annotations

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from pydantic import BaseModel, Field, field_validator, model_validator

from crucible.config.base import SettingsPart
from crucible.ports.chat.gateway import nameable_gateway_kinds
from crucible.ports.traces import TRACE_AFTER
from crucible.receiver_paths import RECEIVER_SECRET_RE, callback_path


def detect_lan_ip() -> str:
    """The host's primary outbound-interface IPv4. A UDP connect sends nothing —
    it just makes the kernel pick the route, revealing the local address. Falls
    back to host.containers.internal if there's no route."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "host.containers.internal"
    finally:
        s.close()


def _seconds_by_gateway(raw: str, app_gateways: tuple[str, ...] = ()) -> dict[str, int]:
    """``TOOL_MAX_GRANT_S_BY_GATEWAY``: ``kind=seconds`` pairs, comma-separated."""
    out: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        kind, sep, seconds = part.partition("=")
        if not sep or not kind.strip() or not seconds.strip().isdigit():
            raise ValueError(f"TOOL_MAX_GRANT_S_BY_GATEWAY: {part!r} is not <gateway>=<seconds>")
        name = kind.strip().lower()
        if name not in nameable_gateway_kinds(app_gateways):
            # A ceiling on a misspelt gateway would quietly guard nothing.
            raise ValueError(
                f"TOOL_MAX_GRANT_S_BY_GATEWAY: {name!r} is not a gateway (one of {', '.join(nameable_gateway_kinds(app_gateways))})"
            )
        out[name] = int(seconds.strip())
    return out


# How a model upstream takes the token: ``bearer`` is ``Authorization: Bearer``;
# any other word is the header the token goes in as it is (``x-api-key``).
AUTH_BEARER = "bearer"


@dataclass(frozen=True)
class ModelUpstream:
    """Where a connections provider's accounts are spent by the model proxy
    (``crucible.model_proxy``): the base URL the runtime's request path is
    appended to, and how the token is presented."""

    url: str
    auth: str = AUTH_BEARER


class ToolSettings(BaseModel):
    """Tool-SERVER config as its own model (not per-tool settings — those belong
    to each tool). Bound from flat env names on Settings (see ``Settings.tools``)
    — flat, not TOOLS__* nested, to avoid colliding with AGENTS_MM_TOKEN__*."""

    enabled: bool
    server_host: str
    server_port: int
    # Ceiling on "allow this tool for a while". Shorter than a secret's by
    # default: leave bash open and you have left everything open.
    max_grant_s: int
    # A ceiling of a gateway's own, by gateway kind; 0 = no window there at
    # all, and none opened elsewhere lets a call from there through.
    max_grant_s_by_gateway: Mapping[str, int] = Field(default_factory=dict)
    # Who may answer a tool's confirmation card, by platform user id. Empty =
    # the person whose message started the turn.
    approvers: tuple[str, ...] = ()
    # How long a call an application granted ahead (``ToolGate.grant_call``)
    # waits to be made before the grant lapses unused.
    call_grant_ttl_s: int = 86400
    # What an agent should CALL, when that is not the same as what this binds.
    # They differ as soon as the agent is not in this container: the bind may be
    # 0.0.0.0 and the caller needs a name that resolves on its own network.
    # Empty = they are the same thing, which is the single-container case.
    public_url: str = ""
    # Whether the server also proxies model calls made with a person's own
    # account (``crucible.model_proxy``); off, such a model is refused.
    model_proxy_enabled: bool = False

    @property
    def server_url(self) -> str:
        return self.public_url or f"http://{self.server_host}:{self.server_port}"


class IntegrationsSettings(BaseModel):
    """The outbound-callback receiver for widgets. Binds 0.0.0.0 (MM reaches it
    from its container); ``public_url`` is what MM actually calls back to."""

    enabled: bool
    host: str
    port: int
    public_url: str  # e.g. http://host.containers.internal:8423
    # Empty = the bare endpoints, trusted on arrival. See Settings.integrations_secret.
    secret: str = ""
    ui_timeout: float  # blocking UI request: seconds to await the human before default-reject

    @property
    def interact_url(self) -> str:
        """Callback for widget/form buttons (a click)."""
        return self._endpoint("interact")

    @property
    def dialog_url(self) -> str:
        """Callback for a modal form's submission."""
        return self._endpoint("dialog")

    def command_url(self, agent: str) -> str:
        """Request URL to register a slash command with, for one agent — the path
        carries the agent, since a command payload doesn't say whom it addresses."""
        return self._endpoint(f"command/{agent}")

    def _endpoint(self, path: str) -> str:
        # Safe join: a trailing slash on public_url must not double up.
        return f"{self.public_url.rstrip('/')}{callback_path(path, secret=self.secret)}"


# How long the runtime's tool extension waits for the tool server to answer a
# call before it gives up and tells the model the call failed (the driver's own
# constant is held equal to this one by a test). A wait for a
# human has to be over well before that: past it, the model is told "failed",
# retries, and a late answer would run the first call as well as the second.
TOOL_CALL_DEADLINE_S = 300.0
# How much earlier than the deadline a human-answer window must close, so the
# refusal reaches the model before the extension stops listening.
_DEADLINE_MARGIN_S = 30.0


class ToolPart(SettingsPart):
    """The tool server, the model proxy, MCP, widget callbacks and traces."""

    # Tool SERVER (env: TOOL_ENABLED / TOOL_SERVER_HOST / TOOL_SERVER_PORT) —
    # read grouped via `.tools`. Per-tool settings live with each tool
    # (env TOOL_<TOOL>_*), loaded by the registry — never declared here.
    tool_enabled: bool = True
    tool_server_host: str = "127.0.0.1"
    tool_server_port: int = 8422
    tool_max_grant_s: int = 900
    # The ceiling by gateway, CSV of kind=seconds ("slack=900,mcp=0"); a
    # gateway not named keeps TOOL_MAX_GRANT_S.
    tool_max_grant_s_by_gateway: str = ""

    # Who may answer a tool's confirmation card (CSV of platform user ids).
    # Empty = the person whose message started the turn.
    tool_approvers: str = ""
    # How long one call an application granted ahead stays usable, in
    # seconds: a step that waited on a person continues within it.
    tool_call_grant_ttl_s: int = Field(default=86400, gt=0)
    # Where agents reach the tool server, when that is not where it binds. Set
    # when the agents run in containers of their own; empty otherwise.
    tool_public_url: str = ""

    @property
    def tools(self) -> ToolSettings:
        return ToolSettings(
            enabled=self.tool_enabled,
            server_host=self.tool_server_host,
            server_port=self.tool_server_port,
            max_grant_s=self.tool_max_grant_s,
            max_grant_s_by_gateway=_seconds_by_gateway(self.tool_max_grant_s_by_gateway, self.app_gateway_kinds()),
            approvers=tuple(a.strip() for a in self.tool_approvers.split(",") if a.strip()),
            call_grant_ttl_s=self.tool_call_grant_ttl_s,
            public_url=self.tool_public_url,
            model_proxy_enabled=self.model_proxy_enabled,
        )

    # -- the model proxy and MCP ---------------------------------------------------

    # The model proxy (docs/connections.md "A model on the person's account"):
    # a conversation entitled to a model on a person's connected account calls
    # it through the tool server, which signs the call with the account. Off =
    # such a model is refused. Where each connections provider's accounts are
    # spent: MODEL_PROXY_URL__<PROVIDER> (the base URL the model's request
    # path is appended to) and MODEL_PROXY_AUTH__<PROVIDER> (``bearer``, the
    # default, or the header the token goes in — ``x-api-key``).
    model_proxy_enabled: bool = False

    def model_proxy_upstreams(self) -> dict[str, ModelUpstream]:
        """Where the model proxy spends each connections provider's accounts:
        MODEL_PROXY_URL__<PROVIDER> names the base URL, MODEL_PROXY_AUTH__<PROVIDER>
        how the token is presented (``bearer`` unless set). The provider is the
        key suffix, lower-cased with '_' back to '-', as the callers' names."""
        merged = {**self._dotenv, **os.environ}
        upstreams: dict[str, ModelUpstream] = {}
        for key, url in merged.items():
            if not key.startswith("MODEL_PROXY_URL__") or not url.strip():
                continue
            suffix = key[len("MODEL_PROXY_URL__"):]
            auth = (self._override(f"MODEL_PROXY_AUTH__{suffix}") or AUTH_BEARER).strip().lower()
            upstreams[suffix.lower().replace("_", "-")] = ModelUpstream(url=url.strip(), auth=auth)
        return upstreams

    # How often the MCP servers' tools are compared with their snapshots again
    # (seconds; 0 = only when a server says they changed or the operator reloads).
    mcp_recheck_s: float = Field(default=300.0, ge=0)

    @property
    def resolved_mcp_path(self) -> Path:
        """The MCP servers the deployment declares (``docs/mcp.md``): ``_mcp``
        beside the agents, one YAML and one snapshot per server."""
        return Path(self.agents_path or ".") / "_mcp"  # crucible.mcp.library.MCP_DIR

    def mcp_values(self) -> dict[str, str]:
        """What a ``${NAME}`` in an MCP server's entry is filled from: the
        engine's process environment, then the ``.env`` beside it — the same
        two places every other secret setting is read from (``docs/mcp.md``)."""
        return {**self._dotenv, **os.environ}

    # -- widget callbacks ----------------------------------------------------------

    # Widget callbacks. Binds 0.0.0.0; MM calls back over
    # host.containers.internal. env: INTEGRATIONS_*
    integrations_enabled: bool = True
    integrations_host: str = "0.0.0.0"
    integrations_port: int = 8423
    integrations_public_url: str = ""  # default: http://host.containers.internal:{port}
    # A segment of every callback path. The receiver answers nothing off that
    # path, so only the platform the URL was handed to can click, submit or
    # run a command. Empty = the bare paths and a warning at startup; an
    # application mints one on first start or the operator sets it by hand.
    integrations_secret: str = ""
    integrations_ui_timeout: float = 90.0  # blocking confirm/select: human-answer window

    @field_validator("integrations_secret")
    @classmethod
    def _secret_is_path_safe(cls, value: str) -> str:
        if value and not RECEIVER_SECRET_RE.fullmatch(value):
            raise ValueError(
                "INTEGRATIONS_SECRET must be at least 16 characters of letters, "
                "digits, '-' or '_': it is a segment of a URL"
            )
        return value

    @model_validator(mode="after")
    def _human_waits_end_before_the_call_deadline(self) -> Self:
        limit = TOOL_CALL_DEADLINE_S - _DEADLINE_MARGIN_S
        if self.integrations_ui_timeout >= limit:
            raise ValueError(
                f"INTEGRATIONS_UI_TIMEOUT must be below {limit:.0f}s: the runtime's "
                f"tool extension gives up on a call after {TOOL_CALL_DEADLINE_S:.0f}s, "
                "and a confirmation answered after that would run a call the model "
                "was already told had failed"
            )
        return self

    @property
    def integrations(self) -> IntegrationsSettings:
        if self.integrations_public_url == "auto":
            # Detect the host's LAN IP so a containerized Mattermost can reach the
            # receiver when host.containers.internal isn't routable. Resolved at
            # startup (the host IP may change); keep that subnet in MM's
            # AllowedUntrustedInternalConnections.
            url = f"http://{detect_lan_ip()}:{self.integrations_port}"
        else:
            url = (
                self.integrations_public_url
                or f"http://host.containers.internal:{self.integrations_port}"
            )
        return IntegrationsSettings(
            enabled=self.integrations_enabled,
            host=self.integrations_host,
            port=self.integrations_port,
            public_url=url,
            secret=self.integrations_secret,
            ui_timeout=self.integrations_ui_timeout,
        )

    # -- what a turn ran -----------------------------------------------------------

    # The widget under a reply that lists the tools the turn ran (env:
    # TOOL_TRACE_*). It shows arguments and outcomes, never results, and needs
    # interactivity — with it off there is nothing to route the click to.
    # Retention is in days of the trace's own age; 0 keeps every one.
    tool_trace_enabled: bool = True
    tool_trace_retention_days: int = 14

    # What becomes of the progress message when the turn ends: `nothing` — it
    # is deleted and the reply stands alone, and no record of the calls is
    # kept for it (an http turn's record is written either way); `button` —
    # it settles into the button that opens the list, backed by the record.
    tool_trace_after: str = "nothing"

    @field_validator("tool_trace_after")
    @classmethod
    def _tool_trace_after_is_known(cls, value: str) -> str:
        word = value.strip().lower()
        if word not in TRACE_AFTER:
            raise ValueError(f"TOOL_TRACE_AFTER: {value!r} is not one of {', '.join(TRACE_AFTER)}")
        return word

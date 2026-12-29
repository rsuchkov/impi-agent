# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The engine's model proxy: a model called with a person's own account.

An agent's process calls its model directly, with the deployment's key in its
environment. A conversation entitled to a model on the person's account
(``runtime.models`` with ``credential: connection:<provider>``,
``crucible.ports.agent.spec``) must not be handed that person's key the same
way: it would be readable in the process's environment, and it would outlive
the turn. Instead the process is told to call the model through this proxy, on
the tool server's own port (``RUNTIME_MODEL_PROXY``), and the proxy — once the
call has proven its session and the turn it is in, as a tool call does — takes
the person's token out of ``Connections`` for that one request, signs the
request with it and streams the model's answer back. The token never leaves
the engine; a 401 ends that connection as it would for a tool.

Which connections provider's accounts stand behind which upstream is the
deployment's to say (``MODEL_PROXY_URL__<PROVIDER>``), never the process's:
the request names the connections provider, the deployment names the URL, so a
process cannot have an unrelated account's token tried at a model's door.
"""

import json
import logging
from collections.abc import Mapping

import aiohttp
from aiohttp import web

from crucible.config import AUTH_BEARER, ModelUpstream
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.connections import ConnectionAccess, NotConnected, connection_wanted
from crucible.ports.turn import TurnScope

logger = logging.getLogger(__name__)

# The proxy's place on the tool server, by connections provider.
MODEL_PROXY_PATH = "/models"
# Headers that are the call's own with the proxy, not the upstream's: how the
# process proved itself, and the auth the runtime put on for the proxy.
_NOT_FORWARDED = frozenset({
    "host", "content-length", "connection", "transfer-encoding", "authorization", "x-api-key",
    "x-tool-token", "x-runtime-session", "x-session-proof",
})
_NOT_RETURNED = frozenset({"content-length", "connection", "transfer-encoding", "content-encoding"})
# A model answers slowly, and a long answer for longer: the read timeout is
# between chunks, not for the whole.
READ_TIMEOUT_S = 300.0
CHUNK = 64 * 1024


def model_proxy_env(server_url: str, connection: str, provider: str) -> dict[str, str]:
    """What a process that calls ``provider``'s models through the proxy, with
    the person's account at ``connection``, is started with."""
    route = {"url": f"{server_url.rstrip('/')}{MODEL_PROXY_PATH}/{connection}", "provider": provider}
    return {MODEL_PROXY_ENV: json.dumps(route, separators=(",", ":"))}


def _refusal(status: int, kind: str, message: str) -> web.Response:
    # The shape every OpenAI-style client reads an error from; the runtime
    # shows the message as the model's failure.
    return web.json_response({"error": {"type": kind, "message": message}}, status=status)


class ModelProxy:
    """Forwards one model request with the person's token.

    ``upstreams``: by connections provider. Which turn may spend which
    provider's accounts is the tool server's door (the turn's own
    ``credential``), not the proxy's: it is handed a request already allowed."""

    def __init__(
        self,
        upstreams: Mapping[str, ModelUpstream],
        *,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        self._upstreams = dict(upstreams)
        self._timeout = aiohttp.ClientTimeout(total=None, connect=30.0, sock_read=read_timeout_s)
        self._http: aiohttp.ClientSession | None = None

    @property
    def providers(self) -> tuple[str, ...]:
        return tuple(sorted(self._upstreams))

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def forward(
        self, request: web.Request, *, agent: str, connection: str, tail: str,
        access: ConnectionAccess, turn: TurnScope | None,
    ) -> web.StreamResponse:
        upstream = self._upstreams.get(connection)
        if upstream is None:
            return _refusal(404, "no_upstream", f"no model upstream is configured for {connection}")
        segments = tail.split("/")
        if any(segment in ("", ".", "..") for segment in segments):
            # The path stays under the base the deployment named: a segment
            # that would climb out of it, or an empty one, is refused before a
            # token is taken out — the person's token goes where the
            # deployment said and nowhere else on that host.
            logger.warning("model proxy: agent %s asked for a path outside %s's upstream; refused", agent, connection)
            return _refusal(400, "bad_path", "the model path must stay under the provider's endpoint")
        try:
            grant = await access.grant(connection)
        except NotConnected as exc:
            # The turn's wrapper flagged ``connection_wanted`` already; the
            # runtime reads this as the model refusing the key.
            return _refusal(401, "not_connected", f"{connection} is not connected for this person ({exc.reason})")
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _NOT_FORWARDED}
        if upstream.auth == AUTH_BEARER:
            headers["Authorization"] = f"Bearer {grant.token.reveal()}"
        else:
            headers[upstream.auth] = grant.token.reveal()
        url = f"{upstream.url.rstrip('/')}/{'/'.join(segments)}"
        if request.query_string:
            url = f"{url}?{request.query_string}"
        body = await request.read()
        if self._http is None:
            self._http = aiohttp.ClientSession(timeout=self._timeout)
        try:
            async with self._http.request(request.method, url, headers=headers, data=body) as answer:
                if answer.status == 401:
                    # The account's token is refused where it was issued: that
                    # connection is over, and the person is asked to connect anew.
                    logger.info("model proxy: %s refused the person's token (agent %s); connection forgotten", connection, agent)
                    await access.forget(grant)
                    if turn is not None:
                        turn.flag(connection_wanted(connection))
                response = web.StreamResponse(
                    status=answer.status,
                    headers={k: v for k, v in answer.headers.items() if k.lower() not in _NOT_RETURNED},
                )
                await response.prepare(request)
                async for chunk in answer.content.iter_chunked(CHUNK):
                    await response.write(chunk)
                await response.write_eof()
                return response
        except aiohttp.ClientError as exc:
            logger.warning("model proxy: %s is unreachable: %s", connection, exc)
            return _refusal(502, "upstream_unreachable", f"the model at {connection} could not be reached")
        except TimeoutError:
            logger.warning("model proxy: %s did not answer in time", connection)
            return _refusal(504, "upstream_timeout", f"the model at {connection} did not answer in time")

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The pages a person's browser reaches: ``GET /oauth/callback``, where a
provider sends them back, and ``/connect/{state}``, the form that asks them
for a credential where a system has no OAuth.

A listener of its own, on its own port — the one part of the application a
person's browser reaches. It finishes the connect the state names (the state
is the proof: it was handed to one person, privately, and works once) and
answers with a short page saying how it went. Nothing else is served here.
The pages are the application's to draw (``CallbackPage``): the outcome page
gets how the connect ended (``CallbackOutcome``), the form gets what to draw
(``CredentialForm``), and each answers with a response of its own — its words,
its picture of the provider, its own content-security policy; the flow around
them — the state, the secret the form hands back, the refusals, the headers
that keep the query out of caches and referrers — stays here.
``DefaultCallbackPage`` is the plain one.

What the request carries is never written down: the access log is off, since
aiohttp's would print the query — the state and the code — and the page
neither repeats them nor lets a browser send them on (no referrer, no cache).
A credential the person enters travels in the form's body once, to the
provider that validates it, and is kept sealed; it is never echoed, logged
or audited.
"""

import html
import logging
from dataclasses import dataclass, replace
from typing import Protocol

from aiohttp import web

from crucible.connections.errors import (
    ACCOUNT_REFUSED,
    CREDENTIAL_REJECTED,
    LINK_DENIED,
    LINK_EXPIRED,
    LINK_FOREIGN,
    LINK_FORGED,
    LINK_REJECTED,
    LinkRefused,
)
from crucible.connections.service import Connections
from crucible.connections.types import Connected, CredentialForm
from crucible.ports.connections import ProviderUnavailable
from crucible.server_port import bound_port

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/oauth/callback"
# The credential form's path, the state after it;
# ``Connections(credential_form_url=)`` is the public address up to and
# including this.
CONNECT_PATH = "/connect"
# A credential form's body: the credential and the form's secret, nothing
# that needs more.
_FORM_MAX_BYTES = 16 * 1024



def content_security_policy(form_action: tuple[str, ...] = ("'self'",)) -> str:
    """The pages' content-security policy: nothing loads but the inline
    style, and a form posts nowhere but ``form_action`` — here, unless a page
    must send the browser on (a consent page, to the client's redirect)."""
    return f"default-src 'none'; style-src 'unsafe-inline'; form-action {' '.join(form_action)}"


# The plain page's; a page of the application's that set no policy of its own gets it.
_DEFAULT_CSP = content_security_policy()
# On every answer, whoever draws the page, where the page set none: the query
# carried the state and the code, and the page must neither be kept nor send
# them on.
SAFE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": _DEFAULT_CSP,
}
_HEADERS = dict(SAFE_HEADERS)

# How a connect that did not go through ended, beside the link's own words
# (``connections.errors``: expired, foreign, denied, rejected, account_refused).
OUTCOME_NOT_A_CONNECT = "not_a_connect"  # no state: this address finishes connects and nothing else
OUTCOME_NO_CODE = "no_code"  # the provider sent no code
OUTCOME_PROVIDER_UNAVAILABLE = "provider_unavailable"
OUTCOME_FAILED = "failed"  # something on our side; the log has it
# The HTTP status each ending answers with, as the plain page does.
OUTCOME_STATUS = {
    OUTCOME_NOT_A_CONNECT: 400, OUTCOME_NO_CODE: 400, LINK_DENIED: 200, LINK_EXPIRED: 400, LINK_FOREIGN: 403,
    LINK_REJECTED: 400, ACCOUNT_REFUSED: 403, OUTCOME_PROVIDER_UNAVAILABLE: 503, OUTCOME_FAILED: 500,
    LINK_FORGED: 403, CREDENTIAL_REJECTED: 400,
}


@dataclass(frozen=True)
class CallbackOutcome:
    """How the connect the person came back from ended, for the page to say.
    ``connected`` when it went through; otherwise ``refusal`` is the word for
    why (``OUTCOME_*`` here, the link's words from ``connections.errors``),
    with ``account`` and ``detail`` filled for an account the application's
    rule refused. ``start_again`` is what the application said to tell a
    person who should start over; ``status`` the HTTP status the plain page
    would answer with."""

    connected: Connected | None = None
    refusal: str = ""
    account: str = ""
    detail: str = ""
    start_again: str = ""

    @property
    def status(self) -> int:
        return 200 if self.connected is not None else OUTCOME_STATUS.get(self.refusal, 400)


class CallbackPage(Protocol):
    """What the person sees in their browser: the application's page for the
    outcome of a connect, and its form that asks for a credential. Both get
    the request as well as what to draw, and answer with any response — a
    page, or a redirect that carries the person on (a second sign-in that
    names them, with a cookie of the application's own for the step) — so a
    connect of several steps is the application's to arrange, and
    ``Connected`` arrives with the request's cookies at hand. Each response
    gets the flow's safety headers added where it set none (no-store,
    no-referrer, nosniff, and the strict content-security policy — nothing
    but inline style, a form posting nowhere but here — where the page set no
    policy of its own; one with a picture sets what it needs). The outcome's
    ``account``, ``detail``, the connected account's names and the form's
    ``hint`` are the provider's or the operator's words: a page that puts them
    in HTML escapes them."""

    async def render(self, outcome: CallbackOutcome, request: web.Request) -> web.StreamResponse: ...

    async def form(self, form: CredentialForm, request: web.Request) -> web.StreamResponse:
        """The form that asks the person for a credential: a password field
        named ``credential`` with autocomplete off, a hidden field ``csrf``
        with the form's secret, posting to ``form.post_url``; the provider's
        ``hint`` says where a credential comes from, and ``form.owner`` whom
        the link was made for — say it, so a person handed somebody else's
        link sees it is not theirs."""
        ...


class SignIns(Protocol):
    """Where a connect made as a sign-in (``Connections.begin(sign_in=True)``)
    goes on once the provider has named the account: whoever asked for the
    sign-in — the MCP gateway's authorization server — takes the person from
    here (a redirect to its next step), with ``Connected.return_to`` saying
    which sign-in it was. The response gets the flow's safety headers added
    where it set none."""

    async def signed_in(self, connected: Connected, request: web.Request) -> web.StreamResponse: ...


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1rem;color:#222}}
h1{{font-size:1.3rem}} button{{font:inherit;padding:.4rem 1.2rem;margin-right:.6rem}} ul{{padding-left:1.2rem}}</style></head>
<body><h1>{title}</h1>{body}</body></html>
"""
_FORM = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1rem;color:#222}}
h1{{font-size:1.3rem}} input{{font:inherit;width:100%;box-sizing:border-box;padding:.4rem}} button{{font:inherit;margin-top:.8rem;padding:.4rem 1rem}}</style></head>
<body><h1>{title}</h1><p>{whom}</p><p>{hint}</p>
<form method="post" action="{action}" autocomplete="off">
<input type="hidden" name="csrf" value="{csrf}">
<label>Credential <input type="password" name="credential" autocomplete="off" autofocus required></label>
<button type="submit">Connect</button></form></body></html>
"""
# What a page that did not connect says to do next. The application knows
# where a connect starts; this default names nowhere in particular.
DEFAULT_START_AGAIN = "Start the connect again from the chat."


def html_page(status: int, title: str, body: str) -> web.Response:
    """A plain page of the engine's — the style every page here shares — with
    ``body`` as HTML the caller has already escaped, and the flow's headers."""
    text = _PAGE.format(title=html.escape(title), body=body)
    return web.Response(status=status, text=text, content_type="text/html", headers=_HEADERS)


def _page(status: int, title: str, text: str) -> web.Response:
    return html_page(status, title, f"<p>{html.escape(text)}</p>")


def safe(response: web.StreamResponse) -> web.StreamResponse:
    """The flow's headers (``SAFE_HEADERS``), where the page set none."""
    for name, value in SAFE_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


class DefaultCallbackPage:
    """The plain page: a title and a sentence, the provider by its id, the
    account by its username — what a deployment with no page of its own gets."""

    async def form(self, form: CredentialForm, request: web.Request) -> web.StreamResponse:
        body = _FORM.format(
            title=html.escape(f"Connect your {form.provider} account"),
            whom=html.escape(
                f"This link was made for {form.owner}. If that is not you, close this page: what you enter here "
                "would be theirs to use." if form.owner else ""
            ),
            hint=html.escape(form.hint or f"Enter a token or key from {form.provider}. It is kept sealed and never shown again."),
            action=html.escape(form.post_url, quote=True), csrf=html.escape(form.csrf, quote=True),
        )
        return web.Response(status=200, text=body, content_type="text/html", headers=_HEADERS)

    async def render(self, outcome: CallbackOutcome, request: web.Request) -> web.StreamResponse:
        connected, again = outcome.connected, outcome.start_again
        if connected is not None:
            who = connected.account.username or connected.account.name or connected.account.id
            return _page(
                200, "Connected",
                f"Your {connected.provider} account {who} is connected. You can close this tab and go back to the chat.",
            )
        status, word = outcome.status, outcome.refusal
        if word == OUTCOME_NOT_A_CONNECT:
            return _page(status, "Not a connect", "This address only finishes a connect started in the chat.")
        if word == OUTCOME_NO_CODE:
            return _page(status, "Not a connect", "The provider sent no code. " + again)
        if word == LINK_DENIED:
            return _page(status, "Not connected", "You declined, so nothing was connected. " + again)
        if word == OUTCOME_PROVIDER_UNAVAILABLE:
            return _page(status, "Try again shortly", "The provider did not answer as it should. " + again)
        if word == OUTCOME_FAILED:
            return _page(status, "Not connected", "Something went wrong on our side. " + again)
        if word == ACCOUNT_REFUSED:
            return _page(
                status, "Not connected",
                f"The account {outcome.account} cannot be connected to you here: {outcome.detail}. "
                "Sign in to the provider as yourself. " + again,
            )
        if word == LINK_FOREIGN:
            return _page(status, "Not connected", "This connect was started by somebody else. " + again)
        if word == LINK_REJECTED:
            return _page(status, "Not connected", "The provider would not confirm the sign-in. " + again)
        if word == CREDENTIAL_REJECTED:
            return _page(status, "Not connected", "The system did not accept that credential. " + again)
        if word == LINK_FORGED:
            return _page(status, "Not connected", "This form was not the one the link opened. " + again)
        return _page(status, "Link expired", "This link has expired or was already used. " + again)


class CallbackServer:
    def __init__(
        self, connections: Connections, *, host: str = "0.0.0.0", port: int = 8429,
        start_again: str = DEFAULT_START_AGAIN, page: CallbackPage | None = None, sign_ins: SignIns | None = None,
    ) -> None:
        self._connections = connections
        self._start_again = start_again
        self._page: CallbackPage = page if page is not None else DefaultCallbackPage()
        # Who takes a sign-in from here; None when nothing here asks for one.
        self._sign_ins = sign_ins
        self._host = host
        self._port = port
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application(client_max_size=_FORM_MAX_BYTES)
        app.router.add_get(CALLBACK_PATH, self._callback)
        app.router.add_get(CONNECT_PATH + "/{state}", self._form)
        app.router.add_post(CONNECT_PATH + "/{state}", self._credential)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self._host, self._port).start()
        logger.info("connections callback on %s:%d%s (%s/{state} for a credential)", self._host, self.port, CALLBACK_PATH, CONNECT_PATH)

    @property
    def port(self) -> int:
        """The port the callback listens on — the one the system chose, after
        ``start``, when it was built with 0."""
        return bound_port(self._runner, self._port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _callback(self, request: web.Request) -> web.StreamResponse:
        return await self._answer(await self._outcome(request), request)

    async def _answer(self, outcome: CallbackOutcome, request: web.Request) -> web.StreamResponse:
        """The page for the outcome — or, for a sign-in, the next step of
        whoever asked for it."""
        connected = outcome.connected
        if connected is not None and connected.sign_in:
            if self._sign_ins is None:
                logger.error("a sign-in finished at the callback, but nothing here takes sign-ins")
                outcome = CallbackOutcome(refusal=OUTCOME_FAILED, start_again=outcome.start_again)
            else:
                return safe(await self._sign_ins.signed_in(connected, request))
        return safe(await self._page.render(outcome, request))

    async def _form(self, request: web.Request) -> web.StreamResponse:
        """The form the link names, or why not: a link that expired, was
        used, or never was gets the outcome page for an expired one."""
        form = await self._connections.form_of(request.match_info["state"])
        if form is None:
            return safe(await self._page.render(CallbackOutcome(refusal=LINK_EXPIRED, start_again=self._start_again), request))
        return safe(await self._page.form(replace(form, start_again=self._start_again), request))

    async def _credential(self, request: web.Request) -> web.StreamResponse:
        """What the person entered. An empty credential draws the form again;
        a post without the form's secret is forged and spends the link."""
        state = request.match_info["state"]
        try:
            posted = await request.post()
        except web.HTTPRequestEntityTooLarge:
            raise
        except Exception:
            posted = {}
        credential = str(posted.get("credential") or "")
        csrf = str(posted.get("csrf") or "")
        if not credential:
            return await self._form(request)
        again = self._start_again
        try:
            connected = await self._connections.finish_with_credential(state, credential, csrf)
        except LinkRefused as exc:
            return safe(await self._page.render(
                CallbackOutcome(refusal=exc.reason, account=exc.account or "", detail=exc.detail or "", start_again=again),
                request,
            ))
        except ProviderUnavailable:
            return safe(await self._page.render(CallbackOutcome(refusal=OUTCOME_PROVIDER_UNAVAILABLE, start_again=again), request))
        except Exception:
            logger.exception("a connect by credential could not be finished")
            return safe(await self._page.render(CallbackOutcome(refusal=OUTCOME_FAILED, start_again=again), request))
        return await self._answer(CallbackOutcome(connected=connected, start_again=again), request)

    async def _outcome(self, request: web.Request) -> CallbackOutcome:
        """Finish the connect the request names, or say why it did not."""
        again = self._start_again
        state = request.query.get("state", "")
        if not state:
            return CallbackOutcome(refusal=OUTCOME_NOT_A_CONNECT, start_again=again)
        if request.query.get("error"):
            await self._connections.refuse(state)
            return CallbackOutcome(refusal=LINK_DENIED, start_again=again)
        code = request.query.get("code", "")
        if not code:
            return CallbackOutcome(refusal=OUTCOME_NO_CODE, start_again=again)
        try:
            connected = await self._connections.finish(state, code)
        except LinkRefused as exc:
            return CallbackOutcome(refusal=exc.reason, account=exc.account or "", detail=exc.detail or "", start_again=again)
        except ProviderUnavailable:
            return CallbackOutcome(refusal=OUTCOME_PROVIDER_UNAVAILABLE, start_again=again)
        except Exception:
            logger.exception("a connect could not be finished")
            return CallbackOutcome(refusal=OUTCOME_FAILED, start_again=again)
        return CallbackOutcome(connected=connected, start_again=again)

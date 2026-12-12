"""ward as an application: what ``build`` wires, and what it refuses to start
without (ward/app.py).

The composition *is* the boundary, written down. This container holds the
credential to the store, so what it does not build — a runtime, a gateway
factory, a scheduler — matters as much as what it does, and the parts it does
build are the ones a reader would otherwise have to take on faith.

Nothing here starts a listener or reaches a network: the questions are which
objects the settings produce, and what happens at startup when the unlock
material is (or is not) on disk.
"""

import asyncio
import os
from pathlib import Path

import pytest

from crucible.gateways.slack import SlackChatClient
from crucible.interactions import InteractionsServer
from ward import app as ward_app
from ward.app import OneBot, _sign_in, _unlock, build
from ward.ca import OPERATOR_CN as OPERATOR
from ward.ca import CertificateAuthority
from ward.cli import _hand_out
from ward.config import WardSettings
from ward.ports import BackendStatus, UnlockMaterial
from ward.vault import VaultBackend


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No developer's own .env or WARD_ variable decides what these build."""
    monkeypatch.chdir(tmp_path)
    for name in [key for key in os.environ if key.startswith("WARD_")]:
        monkeypatch.delenv(name, raising=False)


def _settings(root: Path, **over) -> WardSettings:
    return WardSettings(
        data_dir=str(root / "data"),
        tls_dir=str(root / "tls"),
        mattermost_url="http://mattermost.invalid:8065",
        mattermost_token="t",
        approvers="u1",
        **over,
    )


def _authority(settings: WardSettings) -> None:
    """What `ward init` leaves behind, without the Vault half of the ceremony."""
    settings.tls.mkdir(parents=True, exist_ok=True)
    ca, material = CertificateAuthority.create()
    material.write(settings.ca_cert, settings.ca_key)
    ca.issue_server(settings.names).write(settings.server_cert, settings.server_key)


class StubBackend:
    """A store that is not up yet: unreachable for the first ``misses`` looks,
    then answering (sealed, as every store is after a restart)."""

    def __init__(self, *, misses: int = 0) -> None:
        self.misses = misses
        self.asked = 0

    async def status(self) -> BackendStatus:
        self.asked += 1
        if self.asked <= self.misses:
            return BackendStatus(reachable=False, detail="connection refused")
        return BackendStatus(reachable=True, sealed=True)


class StubBroker:
    def __init__(self, *, opens: bool = True, backend: StubBackend | None = None) -> None:
        self.material: UnlockMaterial | None = None
        self._opens = opens
        self.backend = backend or StubBackend()
        # How many times the store had been looked at when the unlock came —
        # the fact that says whether the broker waited for it.
        self.unlocked_after: int | None = None

    async def unlock(self, material: UnlockMaterial) -> BackendStatus:
        self.material = material
        self.unlocked_after = self.backend.asked
        return BackendStatus(
            reachable=True, sealed=not self._opens, authenticated=self._opens
        )


# -- what it refuses ------------------------------------------------------------


def test_without_a_certificate_authority_it_will_not_start(tmp_path: Path) -> None:
    """Starting anyway would mean a door with no way to tell its callers apart."""
    with pytest.raises(SystemExit) as raised:
        build(_settings(tmp_path))
    assert "ward init" in str(raised.value)


# -- what it wires --------------------------------------------------------------


async def test_it_builds_its_own_store_and_a_backend_at_the_configured_address(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, vault_addr="http://127.0.0.1:8200")
    _authority(settings)

    ward = build(settings)
    try:
        # Its own database, beside the credential — not the engine's.
        assert settings.db_path.parent.is_dir()
        backend = ward.broker.backend
        assert isinstance(backend, VaultBackend)
        # Pointed where the settings said, so a deployment that moves the store
        # off loopback cannot silently keep talking to loopback.
        assert backend._addr == "http://127.0.0.1:8200"
    finally:
        await ward.store.close()


def test_every_agent_is_answered_by_the_same_one_account() -> None:
    """ward runs no agents, so "which agent's client" has one answer — and a
    click on its card resolves a waiting request rather than starting a turn."""
    chat = object()
    bot = OneBot(chat)  # type: ignore[arg-type]
    assert bot.poster("assistant") is chat
    assert bot.poster("builder") is chat
    assert bot.get("anybody") is chat
    assert bot.sink("assistant") is None


# -- startup unlock -------------------------------------------------------------


async def test_mounted_material_is_handed_to_the_broker_at_startup(
    tmp_path: Path,
) -> None:
    unseal, secret_id = tmp_path / "unseal", tmp_path / "secret-id"
    unseal.write_text("key-1\n")
    secret_id.write_text("sid-1\n")
    settings = _settings(
        tmp_path, unseal_key_file=str(unseal), secret_id_file=str(secret_id)
    )
    _authority(settings)

    ward = build(settings)
    broker = StubBroker()
    ward.broker = broker  # type: ignore[assignment]
    try:
        await _unlock(ward)
    finally:
        await ward.store.close()
    assert broker.material == UnlockMaterial(unseal_key="key-1", auth_secret="sid-1")


async def test_without_the_files_it_starts_locked_rather_than_failing(
    tmp_path: Path,
) -> None:
    """A deployment that unlocks by hand is the normal case, not an error: ward
    comes up, refuses every request, and says which state it is in. It does not
    wait for the store either — there is nothing it would do once it answered."""
    settings = _settings(tmp_path, unseal_key_file=str(tmp_path / "missing"))
    _authority(settings)

    ward = build(settings)
    broker = StubBroker()
    ward.broker = broker  # type: ignore[assignment]
    try:
        await _unlock(ward)  # must not raise
    finally:
        await ward.store.close()
    assert broker.material is None
    assert broker.backend.asked == 0


def _material(root: Path) -> dict[str, str]:
    unseal, secret_id = root / "unseal", root / "secret-id"
    unseal.write_text("key-1\n")
    secret_id.write_text("sid-1\n")
    return {"unseal_key_file": str(unseal), "secret_id_file": str(secret_id)}


async def test_with_the_files_it_waits_for_the_store_before_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose starts the broker after the store is healthy; a daemon restoring
    containers after a reboot starts them in whatever order it likes. An unlock
    attempted before the store answers fails, and a deployment that chose to run
    unattended is then locked with the key sitting right beside it."""
    monkeypatch.setattr(ward_app, "_STORE_POLL_S", 0.01)
    settings = _settings(tmp_path, **_material(tmp_path))
    _authority(settings)

    ward = build(settings)
    broker = StubBroker(backend=StubBackend(misses=3))
    ward.broker = broker  # type: ignore[assignment]
    try:
        await _unlock(ward)
    finally:
        await ward.store.close()
    assert broker.material == UnlockMaterial(unseal_key="key-1", auth_secret="sid-1")
    # Three refusals, then an answer, THEN the unlock — not the other way round.
    assert broker.unlocked_after == 4


async def test_a_store_that_never_comes_up_gets_one_try_and_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The wait has an end, and the process outlives it: a locked broker with a
    warning in the log is what an operator can act on, a container that waits
    for ever is not. The attempt is still made — the store's own answer is the
    message that says what is wrong."""
    monkeypatch.setattr(ward_app, "_STORE_WAIT_S", 0.05)
    monkeypatch.setattr(ward_app, "_STORE_POLL_S", 0.01)
    settings = _settings(tmp_path, **_material(tmp_path))
    _authority(settings)

    ward = build(settings)
    broker = StubBroker(opens=False, backend=StubBackend(misses=10_000))
    ward.broker = broker  # type: ignore[assignment]
    try:
        with caplog.at_level("WARNING"):
            await _unlock(ward)  # must not raise, must not hang
    finally:
        await ward.store.close()
    assert broker.material is not None
    assert "did not come up" in caplog.text


async def test_material_that_does_not_open_the_store_does_not_stop_the_process(
    tmp_path: Path,
) -> None:
    """Same reasoning the other way round: the key was there and did not work.
    That is a warning in the log and a locked broker, not a container that
    restarts for ever."""
    key = tmp_path / "unseal"
    key.write_text("wrong-key")
    settings = _settings(tmp_path, unseal_key_file=str(key))
    _authority(settings)

    ward = build(settings)
    ward.broker = StubBroker(opens=False)  # type: ignore[assignment]
    try:
        await _unlock(ward)  # must not raise
    finally:
        await ward.store.close()


# -- what the ceremony hands out --------------------------------------------------


def test_the_operator_identity_lands_where_an_operator_can_reach_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ward init` runs inside the broker's container, and the operator does not.
    Without this the only certificate that may drive the broker would sit in the
    broker's own volume and every administrative command would answer 404."""
    settings = _settings(
        tmp_path,
        issued_dir=str(tmp_path / "issued"),
        operator_dir=str(tmp_path / "operator"),
    )
    ca, _ = CertificateAuthority.create()
    operator = ca.issue_client(OPERATOR)

    _hand_out(settings, ca, operator)

    issued, operator_dir = tmp_path / "issued", tmp_path / "operator"
    assert (operator_dir / "operator.crt").read_text() == operator.certificate
    assert (operator_dir / "ca.crt").read_text() == ca.certificate
    # Everyone verifies the broker with the CA, so it goes to both.
    assert (issued / "ca.crt").read_text() == ca.certificate
    # And the operator's identity goes ONLY there. The agents' directory is
    # mounted by the container the agents run in; a certificate that
    # administers the broker in it would be one any agent could read.
    assert not (issued / "operator.crt").exists()
    assert not (issued / "operator.key").exists()
    # The signing key travels to neither: a key on a mounted side would let that
    # side mint an agent.
    assert not (issued / "ca.key").exists()
    assert not (operator_dir / "ca.key").exists()
    assert str(operator_dir) in capsys.readouterr().out


def test_an_unmounted_directory_says_what_to_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The material has already been printed by then, so this cannot raise — it
    tells the operator what to do instead."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    settings = _settings(
        tmp_path,
        issued_dir=str(blocked / "issued"),
        operator_dir=str(blocked / "operator"),
    )
    ca, _ = CertificateAuthority.create()

    _hand_out(settings, ca, ca.issue_client(OPERATOR))

    assert "by hand" in capsys.readouterr().err


# -- signing in -------------------------------------------------------------------


class StubSignIn:
    def __init__(self, fails: bool = False) -> None:
        self.calls = 0
        self._fails = fails

    async def __call__(self) -> str:
        self.calls += 1
        if self._fails:
            raise RuntimeError("Invalid or expired session, please login again")
        return "ward"


async def test_the_chat_account_is_signed_in_before_serving(tmp_path: Path) -> None:
    """A token in the driver's options is not a session. Without this call the
    first request for a credential fails to post its card, and the ledger fills
    with `no_approver` for a broker that looks configured."""
    settings = _settings(tmp_path)
    _authority(settings)
    ward = build(settings)
    stub = StubSignIn()
    ward.chat.sign_in = stub  # type: ignore[method-assign]
    try:
        await _sign_in(ward)
    finally:
        await ward.store.close()
    assert stub.calls == 1


async def test_a_chat_account_that_will_not_sign_in_does_not_stop_the_broker(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It can still serve what needs no human, and still be driven by an
    operator — including to find out why. The log names the knobs of the
    platform this deployment is on, not the other one's."""
    settings = _settings(tmp_path)
    _authority(settings)
    ward = build(settings)
    ward.chat.sign_in = StubSignIn(fails=True)  # type: ignore[method-assign]
    try:
        with caplog.at_level("ERROR"):
            await _sign_in(ward)  # must not raise
    finally:
        await ward.store.close()
    assert "WARD_MATTERMOST_TOKEN" in caplog.text

    slack = build(_slack_settings(tmp_path))
    slack.chat.sign_in = StubSignIn(fails=True)  # type: ignore[method-assign]
    caplog.clear()
    try:
        with caplog.at_level("ERROR"):
            await _sign_in(slack)
    finally:
        await slack.listener.stop()
        await slack.store.close()
    assert "WARD_SLACK_BOT_TOKEN" in caplog.text and "MATTERMOST" not in caplog.text


def test_the_receiver_knows_where_a_modal_submits(tmp_path: Path) -> None:
    """A dialog the platform has nowhere to send back is a dialog it refuses to
    open — which is every operator modal in the chat surface."""
    settings = _settings(tmp_path, callback_public_url="http://ward:8426")
    _authority(settings)
    ward = build(settings)
    assert settings.dialog_url == "http://ward:8426/dialog"
    assert isinstance(ward.listener, InteractionsServer)
    assert ward.listener._dialog_submit_url == settings.dialog_url
    # A refused callback sends the operator to the broker's own setting.
    assert ward.listener._secret_setting == "WARD_CALLBACK_SECRET"
    asyncio.run(ward.store.close())


# -- the other platform -------------------------------------------------------------


def _slack_settings(root: Path) -> WardSettings:
    settings = _settings(
        root, gateway="slack", slack_bot_token="xoxb-fake", slack_app_token="xapp-fake"
    )
    _authority(settings)
    return settings


async def test_on_slack_the_socket_is_the_receiver_and_no_port_is_bound(tmp_path: Path) -> None:
    """Socket Mode delivers clicks, modal submits and the slash command down the
    connection the app already holds: no HTTP receiver, no callback URL baked
    into a card, no command token. The one account still posts and opens DMs."""
    ward = build(_slack_settings(tmp_path))
    try:
        assert isinstance(ward.chat.chat, SlackChatClient)
        assert not isinstance(ward.listener, InteractionsServer)
        assert ward.chat.callback_url == ""
        assert ward.broker._callback_url == ""
    finally:
        await ward.listener.stop()  # the socket handler's own aiohttp session
        await ward.store.close()


def test_a_platform_ward_does_not_know_is_refused_by_name(tmp_path: Path) -> None:
    settings = _settings(tmp_path, gateway="irc")
    _authority(settings)
    with pytest.raises(SystemExit, match="mattermost, slack"):
        build(settings)


def test_the_receiver_is_keyed_with_the_callback_secret(tmp_path: Path) -> None:
    """The broker's receiver lives under its own secret, and every URL the
    broker hands the platform carries it."""
    settings = _settings(
        tmp_path, callback_public_url="http://ward:8426", callback_secret="k2Xy8qLmN0pRsTuVwZ"
    )
    _authority(settings)
    ward = build(settings)
    assert settings.interact_url == "http://ward:8426/k2Xy8qLmN0pRsTuVwZ/interact"
    assert settings.dialog_url == "http://ward:8426/k2Xy8qLmN0pRsTuVwZ/dialog"
    assert isinstance(ward.listener, InteractionsServer)
    assert ward.listener._secret == "k2Xy8qLmN0pRsTuVwZ"
    asyncio.run(ward.store.close())


def test_a_broker_without_a_callback_secret_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)
    _authority(settings)
    with caplog.at_level("WARNING"):
        ward = build(settings)
    assert "WARD_CALLBACK_SECRET" in caplog.text
    asyncio.run(ward.store.close())


def test_the_broker_scrubs_what_it_logs(monkeypatch) -> None:
    """It handles secrets by name all day: what slips into a line goes first."""
    import argparse
    import logging
    from types import SimpleNamespace

    import ward.cli as entry
    from crucible.redaction import ScrubbingFilter

    async def no_run(settings) -> None:
        return None

    monkeypatch.setattr(entry, "load_settings", lambda: SimpleNamespace(log_level="INFO"))
    monkeypatch.setattr(entry, "run", no_run)
    root = logging.getLogger()
    try:
        assert entry._cmd_serve(argparse.Namespace()) == 0
        assert root.handlers and all(
            any(isinstance(f, ScrubbingFilter) for f in handler.filters) for handler in root.handlers
        )
    finally:
        for handler in root.handlers:
            for scrubber in [f for f in handler.filters if isinstance(f, ScrubbingFilter)]:
                handler.removeFilter(scrubber)


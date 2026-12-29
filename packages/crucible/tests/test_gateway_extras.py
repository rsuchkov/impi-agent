# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The chat platforms are extras of the library (crucible-kit[slack],
crucible-kit[mattermost]): the gateways beside them load neither platform's
library, and asking the factory for a platform that is not installed says
which extra to install. Imports are measured in a fresh interpreter, where
nothing an earlier test loaded is in ``sys.modules``."""

import subprocess
import sys
import textwrap

import pytest

from crucible.gateways import factory as factory_module
from crucible.gateways.factory import GatewayFactory
from crucible.gateways.handle import GatewayConfig
from crucible.loopguard import LoopGuard

PLATFORM_LIBRARIES = ("slack_bolt", "slack_sdk", "mattermostautodriver")


def _run_fresh(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True, text=True, timeout=60, check=False,
    )


def test_the_gateways_beside_the_platforms_and_a_ws_handle_load_no_platform_library() -> None:
    # Every module of the package but the platforms' own, a module added later
    # included: imported, none loads a platform's library.
    result = _run_fresh(f"""
        import importlib
        import pkgutil
        import sys

        import crucible.gateways

        def import_all(package):
            # walk_packages would import the platforms' packages to look inside.
            for module in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
                if module.name not in ("crucible.gateways.slack", "crucible.gateways.mattermost"):
                    imported = importlib.import_module(module.name)
                    if module.ispkg:
                        import_all(imported)

        import_all(crucible.gateways)
        from crucible.gateways import GatewayConfig, GatewayFactory
        from crucible.gateways.ws import WsHub
        from crucible.loopguard import LoopGuard

        class Directory:
            def agent_user_ids(self):
                return frozenset()

            def list_agents(self):
                return []

        hub = WsHub("127.0.0.1", 0, {{"one": ("tok", None)}}, directory=Directory())
        factory = GatewayFactory(directory=Directory(), loop_guard=LoopGuard(), dispatcher=None, ws_hub=hub)
        handle = factory.create("assistant", GatewayConfig(kind="ws"))
        assert handle is not None
        print(sorted(name for name in {PLATFORM_LIBRARIES!r} if name in sys.modules))
    """)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


@pytest.mark.parametrize(("kind", "library", "config"), [
    ("slack", "slack_bolt", 'GatewayConfig(kind="slack", slack_bot_token="xoxb-fake", slack_app_token="xapp-fake")'),
    ("mattermost", "mattermostautodriver",
     'GatewayConfig(kind="mattermost", mattermost_url="http://mm.example.com", mm_token="tok")'),
])
def test_a_platform_that_is_not_installed_names_its_extra(kind: str, library: str, config: str) -> None:
    result = _run_fresh(f"""
        import sys

        sys.modules[{library!r}] = None  # as though the extra were not installed

        from crucible.gateways import GatewayConfig, GatewayFactory
        from crucible.loopguard import LoopGuard

        factory = GatewayFactory(directory=None, loop_guard=LoopGuard(), dispatcher=None)
        try:
            factory.create("assistant", {config})
        except ImportError as exc:
            print(type(exc).__name__, exc)
    """)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(
        f"ImportError the {kind} gateway needs crucible-kit[{kind}]: pip install 'crucible-kit[{kind}]'"
    ), result.stdout


def test_a_module_of_the_library_that_fails_to_import_is_not_blamed_on_the_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(factory_module._PLATFORM_HANDLE_MODULES, "slack", "crucible.gateways.slack.no_such_module")
    factory = GatewayFactory(directory=None, loop_guard=LoopGuard(), dispatcher=None)  # type: ignore[arg-type]
    with pytest.raises(ModuleNotFoundError) as caught:
        factory.create("assistant", GatewayConfig(kind="slack"))
    assert caught.value.name == "crucible.gateways.slack.no_such_module"
    assert "crucible-kit[slack]" not in str(caught.value)

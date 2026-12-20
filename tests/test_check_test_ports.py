"""scripts/check_test_ports.py: what it calls a fixed port, and what it lets be."""

import ast
import importlib.util
import textwrap
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "check_test_ports", Path(__file__).resolve().parent.parent / "scripts" / "check_test_ports.py",
)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)


def _findings(source: str) -> list[int]:
    """The lines of the calls the guard refuses in ``source``, a test module."""
    tree = ast.parse(textwrap.dedent(source))
    return [call.lineno for call in guard.fixed_binds(tree, guard.port_helpers(tree))]


@pytest.mark.parametrize(
    "source",
    [
        # A server with a fixed default, built without a port, binds the default.
        "async def test():\n    ToolServer(runner, tokens={})\n",
        "async def test():\n    InteractionsServer(dispatcher, codec, presence, secret='s')\n",
        "async def test():\n    CallbackServer(connections)\n",
        # create_server: the loop's by position, the socket module's by its address.
        "async def test(loop):\n    await loop.create_server(factory, '127.0.0.1', 8123)\n",
        "def test():\n    socket.create_server(('127.0.0.1', 8123))\n",
        # A name that holds a literal: a local, a module constant whatever its name, a class attribute.
        "async def test():\n    chosen = 8123\n    web.TCPSite(runner, '127.0.0.1', chosen)\n",
        "LISTEN = 8123\n\nasync def test():\n    ToolServer(runner, tokens={}, port=LISTEN)\n",
        "class Rig:\n    port = 8123\n\n    async def start(self):\n        ToolServer(runner, tokens={}, port=self.port)\n",
        # A helper with a port parameter, nested in the test that calls it.
        "async def test():\n    async def serve(app, port):\n        ...\n    await serve(app, 8123)\n",
        # Settings a fixture builds, or a function a coroutine calls, may be served.
        "@pytest.fixture\ndef settings():\n    return Settings(ws_port=8123)\n",
        "def _settings():\n    return Settings(ws_port=8123)\n\nasync def test():\n    _settings()\n",
    ],
)
def test_a_port_the_test_picked_is_refused(source: str) -> None:
    assert _findings(source)


@pytest.mark.parametrize(
    "source",
    [
        "async def test():\n    ToolServer(runner, tokens={}, port=0)\n",
        "async def test():\n    ToolServer(runner, **options)\n",  # the mapping may carry it
        "def test():\n    socket.create_server(('127.0.0.1', 0))\n",
        # A local assigned anything but a literal somewhere in its scope.
        "async def test(server):\n    chosen = 8123\n    chosen = server.port\n    web.TCPSite(runner, '127.0.0.1', chosen)\n",
        # A parameter is the caller's, not a pick.
        "async def serve(app, port):\n    web.TCPSite(runner, '127.0.0.1', port)\n",
        # Settings a synchronous test only reads.
        "def test():\n    assert Settings(ws_port=8123).ws_port == 8123\n",
        # A number only in a URL is not a bind.
        "async def test():\n    await client.get('http://127.0.0.1:8123/')\n",
    ],
)
def test_a_port_the_system_gave_or_no_bind_at_all_passes(source: str) -> None:
    assert _findings(source) == []

#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""No test binds a server to a port it chose itself.

The suite runs in parallel (``make test`` runs ``pytest -n auto``): a test that
listens on a fixed number collides with another doing the same, or with
anything else on the machine, and fails as ``Address already in use`` — or,
worse, talks to the other test's server and fails as something else. A test
asks the system instead: it builds the server with port 0 and reads the port
the server got (``.port`` after ``start()``), or takes one from
``free_port()`` in ``crucible.testing.servers`` where the address must be
known first.

The rule, over every ``tests/**/*.py``: a call may not hand a listener a
nonzero port it picked. A listener's port is

- the ``port`` keyword of any call (``ToolServer(port=…)``, ``TCPSite(port=…)``,
  ``HttpHub(port=…)``, …), and a ``…_port`` one (``connections_port=…`` in
  the settings of an application the test then serves) where something may
  serve it: in a coroutine, in a fixture, or in a function of the module a
  coroutine calls by name — a synchronous test serves nothing, so its
  settings only say;
- the positional port of the listeners that take one: ``TCPSite`` (third),
  ``start_server`` and ``loop.create_server`` (third), ``HttpHub`` /
  ``WsHub`` / ``McpHub`` (second);
- the address tuple of ``.bind((host, N))`` and ``socket.create_server((host, N))``;
- the ``port`` parameter, by keyword or by position, of a function, a class
  or a method defined in the same file — at any depth, a helper nested in a
  test included — in ``tests/conftest.py`` or under ``tests/fakes/``, or
  imported by name, at the head of the module, from another test module or
  from a stand-in the package ships (``crucible.testing``, a driver's
  ``testing``): a test's own helper that starts a server on the port, or
  talks to the one that does.

A picked port is an integer literal other than 0; a name that holds one — a
module constant, or a local variable every assignment of which in its scope
is such a literal; or an attribute whose name a class body in the module
assigns such a literal (``self.PORT``, ``Rig.port``).

And a server whose port has a fixed default (``REQUIRES_PORT``: the tool
server's 8422, the interactions server's 8423, …; an application's own, named
in ``--requires-port``) binds that default when a
call does not name one: such a call without a ``port`` — by keyword, or a
``**`` mapping that may carry it — is a finding too.

What it does not see, so review still has to:

- a port that arrives through anything but a literal, a name or an attribute
  as above — a function's return value, an item of a list or dict, a
  parameter of the enclosing function, a value read from the environment;
- a ``…_port`` literal in a synchronous function that a coroutine reaches
  only through another function, an import, or a fixture of another module;
- settings that keep a fixed default port (``WS_PORT``'s 8424, ``HTTP_PORT``'s
  8428, …) because the test never set the field: only the servers in
  ``REQUIRES_PORT`` are known to need a port;
- a listener this script does not know by name, taking its port by position.

A number that only appears in a URL is not a bind and is not read: a client
pointed at a port nobody listens on is a test of the refusal, and a low fixed
number stays clear of the range the system hands out for port 0 (32768 and up
on Linux). Where "nobody listens" must hold, ``free_port()`` says so best. A
literal that must stay goes in ALLOWED with its reason; the check fails again
once the line stops offending.

Run by ``make lint`` over the tests directory named on the command line.
This file is the library's own check (``scripts/check_test_ports.py`` in
impi-lab/crucible), kept here so that this repository's tests are held to the
same rule; it differs only in where it finds the stand-ins the library ships
— in the installed package. When the library's check changes, this copy
follows it. ``ALLOWED`` below is the library's list, read only when the check
runs over the library's own tests: a test here has no allowance, and a
literal that must stay is a reason to change the test.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Where the library is installed: this copy of the check runs in a repository
# built on the library, so the stand-ins are read from the installed package.
_LIBRARY_SPEC = importlib.util.find_spec("crucible")
SOURCE_ROOT = (
    Path(_LIBRARY_SPEC.origin).resolve().parent.parent
    if _LIBRARY_SPEC is not None and _LIBRARY_SPEC.origin is not None else None
)
# The stand-ins the library ships for tests, as paths beside the package: their
# helpers are shared by every test that imports them, an application's
# included.
SHIPPED_STAND_INS = ("crucible/testing/*.py", "crucible/runtimes/*/testing.py")

# The listeners whose port comes by position, and at which index.
POSITIONAL_PORT = {
    "TCPSite": 2, "start_server": 2, "create_server": 2, "HttpHub": 1, "WsHub": 1, "McpHub": 1,
}

# The library's servers whose port has a fixed default: built without one,
# they bind it. An application names its own with --requires-port.
REQUIRES_PORT = frozenset({"ToolServer", "InteractionsServer", "CallbackServer"})

# "<path relative to the directory above the tests>:<the offending call's
# source line, stripped>" -> the reason a reader deserves.
ALLOWED: dict[str, str] = {
    "tests/test_conversation_profiles.py:ToolSettings(enabled=enabled, server_host=\"127.0.0.1\", server_port=8422, "
    "max_grant_s=900, model_proxy_enabled=model_proxy_enabled),": (
        "settings only: the tests enrol agents and read the URLs written for them (the model proxy's names the "
        "port); nothing builds the server"
    ),
}

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _callee(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _literal_port(node: ast.expr | None) -> bool:
    """A nonzero integer literal."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value != 0
    )


class NameScope:
    """The names one function (or the module) binds to a picked port: those
    every assignment of which, in this scope, is a nonzero integer literal."""

    def __init__(self, body: list[ast.stmt], parent: NameScope | None, *, parameters: frozenset[str] = frozenset()) -> None:
        self.parent = parent
        literal: set[str] = set()
        other: set[str] = set(parameters)
        for node in _own_nodes(body):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign | ast.AugAssign):
                targets, value = [node.target], node.value
            elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
                other |= _names_in(node.target)
                continue
            elif isinstance(node, ast.With | ast.AsyncWith):
                for item in node.items:
                    if item.optional_vars is not None:
                        other |= _names_in(item.optional_vars)
                continue
            elif isinstance(node, ast.NamedExpr):
                targets, value = [node.target], node.value
            for target in targets:
                if isinstance(target, ast.Name) and _literal_port(value) and not isinstance(node, ast.AugAssign):
                    literal.add(target.id)
                else:
                    other |= _names_in(target)
        self.bound = frozenset(literal | other)
        self.picked = frozenset(literal - other)

    def holds_picked_port(self, name: str) -> bool:
        scope: NameScope | None = self
        while scope is not None:
            if name in scope.bound:
                return name in scope.picked
            scope = scope.parent
        return False


def _names_in(target: ast.expr) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _own_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node of a scope's body, not descending into a nested function,
    class or lambda (a scope of its own)."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, FunctionNode | ast.ClassDef | ast.Lambda):
                stack.append(child)


def class_port_attributes(tree: ast.Module) -> frozenset[str]:
    """The attribute names a class body anywhere in the module assigns a
    nonzero integer literal."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, ast.Assign) and _literal_port(member.value):
                    names |= {t.id for t in member.targets if isinstance(t, ast.Name)}
                elif isinstance(member, ast.AnnAssign) and _literal_port(member.value) and isinstance(member.target, ast.Name):
                    names.add(member.target.id)
    return frozenset(names)


def _port_position(function: FunctionNode, *, method: bool) -> int | None:
    """Where ``port`` sits among a function's positional parameters as a caller
    passes them (``self`` dropped from a method); -1 when it is keyword-only,
    None when there is none."""
    positional = [a.arg for a in function.args.posonlyargs + function.args.args]
    if method:
        positional = positional[1:]
    if "port" in positional:
        return positional.index("port")
    if "port" in [a.arg for a in function.args.kwonlyargs]:
        return -1
    return None


def port_helpers(tree: ast.Module, *, nested: bool = True) -> dict[str, int]:
    """The functions, classes and methods with a ``port`` parameter, by the
    name a call uses and the parameter's position (``-1`` when keyword-only).
    ``nested`` takes in those defined inside a function too — a file's own,
    not ones another module could import."""
    helpers: dict[str, int] = {}

    def visit(body: list[ast.stmt], *, top: bool) -> None:
        for node in body:
            if isinstance(node, FunctionNode):
                position = _port_position(node, method=False)
                if position is not None:
                    helpers[node.name] = position
                if nested:
                    visit(node.body, top=False)
            elif isinstance(node, ast.ClassDef):
                for member in node.body:
                    if not isinstance(member, FunctionNode):
                        continue
                    position = _port_position(member, method=True)
                    if position is not None:
                        helpers[node.name if member.name == "__init__" else member.name] = position
                    if nested:
                        visit(member.body, top=False)
            elif nested or top:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.stmt):
                        visit([child], top=top)

    visit(tree.body, top=True)
    return helpers


def _is_fixture(function: FunctionNode) -> bool:
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return True
        if isinstance(target, ast.Name) and target.id == "fixture":
            return True
    return False


def called_from_coroutines(tree: ast.Module) -> frozenset[str]:
    """The names a coroutine in the module calls directly (``helper(…)``)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                    names.add(inner.func.id)
    return frozenset(names)


def _calls_in_context(tree: ast.Module, served_by_coroutines: frozenset[str]) -> Iterator[tuple[ast.Call, bool, NameScope]]:
    """Every call, with whether something may serve what it builds (see the
    module's docstring) and the scope it is written in."""

    def walk(node: ast.AST, serving: bool, scope: NameScope) -> Iterator[tuple[ast.Call, bool, NameScope]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FunctionNode | ast.Lambda):
                args = child.args
                parameters = frozenset(
                    a.arg for a in args.posonlyargs + args.args + args.kwonlyargs
                ) | frozenset(a.arg for a in (args.vararg, args.kwarg) if a is not None)
                body = child.body if isinstance(child, FunctionNode) else [ast.Expr(child.body)]
                inner = NameScope(body, scope, parameters=parameters)
                inner_serving = isinstance(child, ast.AsyncFunctionDef) or (
                    isinstance(child, ast.FunctionDef) and (_is_fixture(child) or child.name in served_by_coroutines)
                )
                yield from walk(child, inner_serving, inner)
            else:
                if isinstance(child, ast.Call):
                    yield child, serving, scope
                yield from walk(child, serving, scope)

    yield from walk(tree, False, NameScope(tree.body, None))


def fixed_binds(
    tree: ast.Module, helpers: dict[str, int], requires_port: frozenset[str] = REQUIRES_PORT,
) -> list[ast.Call]:
    """Every call in the module that hands a listener a picked port, or builds
    a server with a fixed default without naming its port."""
    attributes = class_port_attributes(tree)
    found = []
    for node, serving, scope in _calls_in_context(tree, called_from_coroutines(tree)):

        def picked(value: ast.expr | None, scope: NameScope = scope) -> bool:
            if isinstance(value, ast.Name):
                return scope.holds_picked_port(value.id)
            if isinstance(value, ast.Attribute):
                return value.attr in attributes
            return _literal_port(value)

        name = _callee(node)
        if any(
            k.arg is not None
            and (k.arg == "port" or (serving and k.arg.endswith("_port")))
            and picked(k.value)
            for k in node.keywords
        ):
            found.append(node)
            continue
        if name == "create_server" and node.args and isinstance(node.args[0], ast.Tuple):
            address = node.args[0]  # socket.create_server((host, port))
            if len(address.elts) >= 2 and picked(address.elts[1]):
                found.append(node)
            continue
        index = POSITIONAL_PORT.get(name, helpers.get(name, -1))
        if 0 <= index < len(node.args) and picked(node.args[index]):
            found.append(node)
            continue
        if name == "bind" and node.args:
            address = node.args[0]
            if isinstance(address, ast.Tuple) and len(address.elts) >= 2 and picked(address.elts[1]):
                found.append(node)
            continue
        if name in requires_port and not any(k.arg in ("port", None) for k in node.keywords):
            found.append(node)
    return found


def imported_helpers(tree: ast.Module, helpers_of: dict[str, dict[str, int]]) -> dict[str, int]:
    """The helpers this module imports by name from another test module."""
    found: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module in helpers_of:
            theirs = helpers_of[node.module]
            for alias in node.names:
                if alias.name in theirs:
                    found[alias.asname or alias.name] = theirs[alias.name]
    return found


USAGE = "usage: check_test_ports.py [--requires-port=Name[,Name...]] [<tests directory>]"


def main(argv: list[str]) -> int:
    """The library's own tests and stand-ins; or, given a directory, an
    application's tests — with the servers of its own that bind a default
    port named in ``--requires-port``."""
    options = [arg for arg in argv if arg.startswith("--")]
    argv = [arg for arg in argv if not arg.startswith("--")]
    if len(argv) > 1 or any(not option.startswith("--requires-port=") for option in options):
        print(USAGE)
        return 2
    requires_port = REQUIRES_PORT | {
        name for option in options for name in option.partition("=")[2].split(",") if name
    }
    tests = Path(argv[0]).resolve() if argv else ROOT / "tests"
    if not tests.is_dir():
        print(f"check-test-ports: {tests} is not a directory")
        return 2
    above = tests.parent
    if SOURCE_ROOT is None:
        print("check-test-ports: the library (crucible-kit) is not installed in this environment")
        return 2
    if not any(path for pattern in SHIPPED_STAND_INS for path in SOURCE_ROOT.glob(pattern)):
        print(f"check-test-ports: no stand-in of the library under {SOURCE_ROOT} — did crucible.testing move?")
        return 2
    shipped = {
        path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for pattern in SHIPPED_STAND_INS for path in sorted(SOURCE_ROOT.glob(pattern))
    }
    trees = {
        path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for path in sorted(tests.rglob("*.py"))
    }
    helpers_of = {
        ".".join(path.relative_to(above).with_suffix("").parts): port_helpers(tree, nested=False)
        for path, tree in trees.items()
    }
    helpers_of.update({
        ".".join(path.relative_to(SOURCE_ROOT).with_suffix("").parts): port_helpers(tree, nested=False)
        for path, tree in shipped.items()
    })
    shared: dict[str, int] = {}
    for path in [tests / "conftest.py", *sorted((tests / "fakes").rglob("*.py"))]:
        if path in trees:
            shared.update(port_helpers(trees[path], nested=False))
    allowed = {}
    if not argv:  # the stand-ins are the library's to check, beside its tests; the allowances are its own
        trees.update(shipped)
        above = ROOT
        allowed = ALLOWED
    findings: list[str] = []
    seen: set[str] = set()
    for path, tree in trees.items():
        rel = str(path.relative_to(above))
        lines = path.read_text(encoding="utf-8").splitlines()
        helpers = {**shared, **imported_helpers(tree, helpers_of), **port_helpers(tree)}
        for call in fixed_binds(tree, helpers, requires_port):
            key = f"{rel}:{lines[call.lineno - 1].strip()}"
            if key in allowed:
                seen.add(key)
                continue
            findings.append(f"{rel}:{call.lineno}: a server bound to a fixed port — build it with port 0 and read .port")
    stale = sorted(set(allowed) - seen)
    for line in findings:
        print(line)
    for key in stale:
        print(f"{key}: allowlisted, but no longer binds a fixed port — remove it from ALLOWED")
    if findings or stale:
        print(f"check-test-ports: {len(findings)} fixed-port bind(s), {len(stale)} stale allowance(s)")
        return 1
    print(f"check-test-ports OK ({len(allowed)} allowlisted)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

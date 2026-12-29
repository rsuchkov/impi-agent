# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The names an application takes from the library still import
(``tests/public_names.txt``), an import the docs show is one of them, so is
every public name of a stand-in the package ships — and the package's own
name, where a message or a page tells someone what to install."""

import ast
import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LISTED = [
    line.strip()
    for line in (ROOT / "tests" / "public_names.txt").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.startswith("#")
]


def imports_shown(text: str) -> set[str]:
    """Every ``from crucible… import …`` of the Python examples in a page, as
    the list writes them."""
    shown: set[str] = set()
    for block in re.findall(r"```python\n(.*?)```", text, re.S):
        for found in re.finditer(r"^from (crucible[\w.]*) import (\([^)]*\)|[^\n]+)", block, re.M):
            for name in re.split(r"[,\n]", found.group(2).strip("()")):
                name = name.split("#")[0].strip().split(" as ")[0].strip()
                if name and name != "...":
                    shown.add(f"{found.group(1)}:{name}")
    return shown


@pytest.mark.parametrize("listed", LISTED)
def test_a_listed_name_imports(listed: str) -> None:
    module, _, name = listed.partition(":")
    imported = importlib.import_module(module)
    if name and not hasattr(imported, name):
        importlib.import_module(f"{module}.{name}")  # a submodule taken by name


def test_the_list_is_sorted_and_names_nothing_private_or_twice() -> None:
    assert LISTED == sorted(set(LISTED))
    assert not [listed for listed in LISTED if listed.partition(":")[2].startswith("_")]


@pytest.mark.parametrize("page", sorted([*(ROOT / "docs").glob("*.md"), ROOT / "README.md"]), ids=lambda page: page.name)
def test_an_import_the_docs_show_is_listed(page: Path) -> None:
    assert imports_shown(page.read_text(encoding="utf-8")) <= set(LISTED)


def test_an_example_is_read_for_its_imports() -> None:
    page = "```python\nfrom crucible.tools.base import Tool, ToolContext  # the port\nfrom crucible.config import (\n    Settings,\n)\n```\n"
    assert imports_shown(page) == {"crucible.tools.base:Tool", "crucible.tools.base:ToolContext", "crucible.config:Settings"}


def test_every_stand_in_the_package_ships_is_listed() -> None:
    """What ``crucible.testing`` and a driver's ``testing`` module define is
    for applications to take: a new one is a promise from the day it ships."""
    shipped: set[str] = set()
    for pattern in ("crucible/testing/*.py", "crucible/runtimes/*/testing.py"):
        for path in (ROOT / "src").glob(pattern):
            module = ".".join(path.relative_to(ROOT / "src").with_suffix("").parts)
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    defined = [node.name]
                elif isinstance(node, ast.Assign):
                    defined = [target.id for target in node.targets if isinstance(target, ast.Name)]
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    defined = [node.target.id]
                else:
                    continue
                shipped.update(f"{module}:{name}" for name in defined if not name.startswith("_"))
    assert sorted(shipped - set(LISTED)) == [], "add these to tests/public_names.txt"
    listed_stand_ins = {listed for listed in LISTED if ".testing." in f"{listed.partition(':')[0]}."}
    assert sorted(listed_stand_ins - shipped) == [], "these stand-ins are listed and no longer shipped"


def test_an_extra_is_named_by_the_distributions_name() -> None:
    """The package is imported as ``crucible`` and installed as
    ``crucible-kit``: a message or a page that tells someone to install
    ``crucible[slack]`` sends them to another project's package."""
    by_import_name = re.compile(r"(?<![\w-])crucible\[[a-z{]")
    read = [*(ROOT / "src").rglob("*.py"), *(ROOT / "docs").glob("*.md"), ROOT / "README.md"]
    assert [
        f"{path.relative_to(ROOT)}:{number}"
        for path in read
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if by_import_name.search(line)
    ] == []

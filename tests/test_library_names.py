"""What the packages of this repository take from the library is on the
library's list of public names
(``packages/crucible/tests/public_names.txt``): a name a package's source
starts to import joins the list, where the library's own test holds it in
place; so does a stand-in a test here takes. What else the tests here import
of the library is not held — a test that reaches past the list is the one a
change in the library breaks without a word. And the library knows every
package built beside it by name, so it can refuse to name one."""

import ast
import importlib.util
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = ROOT / "packages" / "crucible"
LISTED = {
    line.strip()
    for line in (LIBRARY / "tests" / "public_names.txt").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.startswith("#")
}
# The sources of every package beside the library: the ones that import it,
# and any that starts to.
BESIDE_LIBRARY = sorted(path for path in (ROOT / "packages").glob("*/src") if path.parent != LIBRARY)


def _taken(directory: Path, *, stand_ins_only: bool) -> set[str]:
    """The library names the Python files under ``directory`` import, as the
    list writes them; of tests, only the stand-ins the library ships."""
    taken: set[str] = set()
    for path in directory.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "crucible":
                if stand_ins_only and "testing" not in node.module.split("."):
                    continue
                taken.update(f"{node.module}:{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import) and not stand_ins_only:
                taken.update(alias.name for alias in node.names if alias.name.split(".")[0] == "crucible")
    return taken


def test_every_library_name_an_application_imports_is_listed() -> None:
    taken: set[str] = set()
    for sources in BESIDE_LIBRARY:
        taken |= _taken(sources, stand_ins_only=False)
    assert taken, "the packages here are built on the library"
    assert sorted(taken - LISTED) == [], "add these to packages/crucible/tests/public_names.txt"


def test_every_stand_in_the_applications_tests_take_is_listed() -> None:
    taken = _taken(ROOT / "tests", stand_ins_only=True)
    assert taken, "the applications' tests take the library's stand-ins"
    assert sorted(taken - LISTED) == [], "add these to packages/crucible/tests/public_names.txt"


def test_the_library_knows_every_package_built_beside_it() -> None:
    """``check_names`` refuses the names it was given: a package added to
    the workspace is unknown to it until it is named there."""
    spec = importlib.util.spec_from_file_location("check_names", LIBRARY / "scripts" / "check_names.py")
    assert spec is not None and spec.loader is not None
    check_names = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_names)
    beside = {
        tomllib.loads(path.read_text(encoding="utf-8"))["project"]["name"]
        for path in (ROOT / "packages").glob("*/pyproject.toml")
        if path.parent != LIBRARY
    }
    assert beside and sorted(beside - set(check_names.APPLICATIONS)) == []

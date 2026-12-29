"""The library the applications are built on comes from the package index, at
one version: the root pyproject.toml holds it there, the lock names its files, and
the images install what the lock names — the agents' image taking two of its
files out of the same release, checked by hash."""

import importlib.util
import re
from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
LIBRARY = "crucible-kit"


def _locked_requirement_module():
    spec = importlib.util.spec_from_file_location("locked_requirement", DEPLOY / "locked_requirement.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lock() -> dict:
    return tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))


def _held_version() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    held = [c for c in project["tool"]["uv"]["constraint-dependencies"] if c.startswith(f"{LIBRARY}==")]
    assert len(held) == 1, "the library is held to one exact version, in one place"
    return held[0].split("==", 1)[1]


def test_the_lock_names_the_version_the_project_holds_the_library_to() -> None:
    locked = [package for package in _lock()["package"] if package["name"] == LIBRARY]
    assert [package["version"] for package in locked] == [_held_version()]
    assert locked[0]["source"] == {"registry": "https://pypi.org/simple"}


def test_no_package_here_pins_the_library_or_takes_it_from_a_path() -> None:
    # One place holds the version; a second number in a package's own
    # manifest would be the one that is forgotten when the first moves.
    for manifest in sorted((ROOT / "packages").glob("*/pyproject.toml")):
        project = tomllib.loads(manifest.read_text(encoding="utf-8"))
        named = [
            requirement
            for group in ([project["project"].get("dependencies", [])]
                          + list(project["project"].get("optional-dependencies", {}).values()))
            for requirement in group if requirement.startswith(LIBRARY)
        ]
        assert all(re.fullmatch(rf"{LIBRARY}(\[[a-z,-]+\])?", requirement) for requirement in named), manifest
        assert LIBRARY not in project.get("tool", {}).get("uv", {}).get("sources", {}), manifest
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert LIBRARY not in root["tool"]["uv"].get("sources", {}), "the root takes the library from a path"
    assert not (ROOT / "packages" / "crucible" / "pyproject.toml").exists(), (
        "packages/crucible is a package again: the library lives in its own repository"
    )


def test_the_locked_requirement_is_the_held_version_with_every_file_hash() -> None:
    line = _locked_requirement_module().locked_requirement(_lock(), LIBRARY)
    requirement, *hashes = line.split(" ")
    assert requirement == f"{LIBRARY}=={_held_version()}"
    # Every file the lock names for the release, each by the lock's own digest.
    (locked,) = (package for package in _lock()["package"] if package["name"] == LIBRARY)
    files = [*locked["wheels"], *([locked["sdist"]] if "sdist" in locked else [])]
    assert files and sorted(hashes) == sorted(f"--hash={file['hash']}" for file in files)
    assert all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", item) for item in hashes)


def test_the_helper_refuses_what_the_lock_cannot_vouch_for(capsys) -> None:
    helper = _locked_requirement_module()
    with pytest.raises(SystemExit, match="not taken from an index"):
        helper.locked_requirement(_lock(), "impi")  # a package of the workspace: no files, no hashes
    with pytest.raises(SystemExit, match="0 times"):
        helper.locked_requirement(_lock(), "no-such-package")
    assert helper.main([]) == 2
    assert helper.main([str(ROOT / "uv.lock"), LIBRARY]) == 0
    assert capsys.readouterr().out.startswith(f"{LIBRARY}==")


def test_the_images_take_the_library_from_the_lock() -> None:
    for name in ("Dockerfile", "Dockerfile.agent", "Dockerfile.ward"):
        text = (DEPLOY / name).read_text(encoding="utf-8")
        assert "packages/crucible" not in text, name
        # Nothing is resolved while an image is built: every sync is the lock's.
        syncs = re.findall(r"uv sync[^\n]*", text)
        assert syncs and all("--frozen" in sync for sync in syncs), name
    agent = (DEPLOY / "Dockerfile.agent").read_text(encoding="utf-8")
    assert "COPY uv.lock deploy/locked_requirement.py /src/" in agent
    install = agent.split("locked_requirement.py /src/uv.lock crucible-kit", 1)[1].split("\n\n", 1)[0]
    # The one release the lock names, by hash, as built files, and nothing it depends on.
    for flag in ("--no-deps", "--require-hashes", "--only-binary :all:", "--target /opt/crucible"):
        assert flag in install, flag

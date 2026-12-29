"""The library's pages are taken from the source distribution uv.lock names,
by its hash, and nothing else is written or replaced."""

import hashlib
import importlib.util
import io
import re
import tarfile
from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"


def _library_pages_module():
    spec = importlib.util.spec_from_file_location("library_pages", DEPLOY / "library_pages.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sdist(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _lock(archive: bytes, url: str = "https://files.example/pkg-1.0.tar.gz") -> dict:
    digest = "sha256:" + hashlib.sha256(archive).hexdigest()
    return {"package": [{"name": "pkg", "version": "1.0", "sdist": {"url": url, "hash": digest}}]}


ARCHIVE = _sdist({
    "pkg-1.0/docs/README.md": b"index",
    "pkg-1.0/docs/guides/first.md": b"first",
    "pkg-1.0/src/pkg/__init__.py": b"code",
    "pkg-1.0/README.md": b"not a page",
})


def test_the_pages_of_the_locked_version_are_written_and_nothing_else(tmp_path: Path) -> None:
    pages = _library_pages_module()
    asked: list[str] = []

    def fetch(url: str) -> bytes:
        asked.append(url)
        return ARCHIVE

    destination = tmp_path / "docs" / "library"
    assert pages.write_library_pages(_lock(ARCHIVE), "pkg", destination, fetch) == "1.0"

    assert asked == ["https://files.example/pkg-1.0.tar.gz"]
    written = sorted(str(path.relative_to(destination)) for path in destination.rglob("*") if path.is_file())
    assert written == [".library-version", "README.md", "guides/first.md"]
    assert (destination / "guides" / "first.md").read_bytes() == b"first"
    assert (destination / ".library-version").read_text(encoding="utf-8") == "pkg==1.0\n"


def test_an_archive_that_is_not_the_locked_one_writes_nothing(tmp_path: Path) -> None:
    pages = _library_pages_module()
    other = b"not even an archive: the hash is checked before anything is unpacked"

    with pytest.raises(SystemExit, match="does not match the sha256"):
        pages.write_library_pages(_lock(ARCHIVE), "pkg", tmp_path / "library", lambda url: other)

    assert not (tmp_path / "library").exists()


def test_a_later_run_replaces_its_own_pages_and_no_one_elses(tmp_path: Path) -> None:
    pages = _library_pages_module()
    destination = tmp_path / "library"
    pages.write_library_pages(_lock(ARCHIVE), "pkg", destination, lambda url: ARCHIVE)
    newer = _sdist({"pkg-1.0/docs/README.md": b"newer index"})

    newer_lock = _lock(newer)
    newer_lock["package"][0]["version"] = "1.1"

    pages.write_library_pages(newer_lock, "pkg", destination, lambda url: newer)

    assert (destination / "README.md").read_bytes() == b"newer index"
    assert not (destination / "guides").exists()  # a page the newer version dropped does not linger

    theirs = tmp_path / "notes"
    theirs.mkdir()
    (theirs / "mine.md").write_text("kept", encoding="utf-8")
    with pytest.raises(SystemExit, match="was not written by this script"):
        pages.write_library_pages(_lock(ARCHIVE), "pkg", theirs, lambda url: ARCHIVE)
    assert (theirs / "mine.md").read_text(encoding="utf-8") == "kept"


def test_an_interrupted_run_does_not_stand_in_the_way_of_the_next(tmp_path: Path, monkeypatch) -> None:
    pages = _library_pages_module()
    destination = tmp_path / "library"
    pages.write_library_pages(_lock(ARCHIVE), "pkg", destination, lambda url: ARCHIVE)
    newer = _sdist({"pkg-1.0/docs/README.md": b"newer index", "pkg-1.0/docs/more.md": b"more"})
    newer_lock = _lock(newer)
    newer_lock["package"][0]["version"] = "1.1"
    write_bytes, written = Path.write_bytes, []

    def interrupted(path: Path, content: bytes) -> int:
        if written:
            raise KeyboardInterrupt
        written.append(path)
        return write_bytes(path, content)

    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr(Path, "write_bytes", interrupted)
        pages.write_library_pages(newer_lock, "pkg", destination, lambda url: newer)
    assert (destination / "README.md").read_bytes() == b"index"  # the old pages are whole

    assert pages.write_library_pages(newer_lock, "pkg", destination, lambda url: newer) == "1.1"
    assert (destination / "more.md").read_bytes() == b"more"
    assert [path.name for path in tmp_path.iterdir()] == ["library"]


def test_the_locked_version_already_there_is_not_fetched_again(tmp_path: Path) -> None:
    pages = _library_pages_module()
    destination = tmp_path / "library"
    pages.write_library_pages(_lock(ARCHIVE), "pkg", destination, lambda url: ARCHIVE)

    def offline(url: str) -> bytes:
        raise AssertionError("fetched again")

    assert pages.write_library_pages(_lock(ARCHIVE), "pkg", destination, offline) == "1.0"


def test_what_the_lock_or_the_archive_cannot_vouch_for_is_refused(tmp_path: Path) -> None:
    pages = _library_pages_module()
    climbing = _sdist({"pkg-1.0/docs/../../outside.md": b"x"})
    with pytest.raises(SystemExit, match="refusing a path"):
        pages.write_library_pages(_lock(climbing), "pkg", tmp_path / "deep" / "a", lambda url: climbing)
    assert list(tmp_path.rglob("*")) == []

    without_pages = _sdist({"pkg-1.0/src/pkg/__init__.py": b"code"})
    with pytest.raises(SystemExit, match="has no docs/"):
        pages.write_library_pages(_lock(without_pages), "pkg", tmp_path / "b", lambda url: without_pages)

    for lock in (
        {"package": []},
        {"package": [{"name": "pkg", "version": "1.0"}]},  # no source distribution
        {"package": [{"name": "pkg", "version": "1.0", "sdist": {"url": "https://x/y", "hash": "md5:0"}}]},
    ):
        with pytest.raises(SystemExit):
            pages.write_library_pages(lock, "pkg", tmp_path / "c", lambda url: ARCHIVE)

    with pytest.raises(SystemExit, match="not https"):
        pages.download("http://files.example/pkg-1.0.tar.gz")
    with pytest.raises(SystemExit, match="not https"):
        pages.download("file:///etc/hostname")


def test_the_engine_image_takes_the_pages_of_the_version_the_lock_names() -> None:
    pages = _library_pages_module()
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    held = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["constraint-dependencies"]

    version, url, digest = pages.locked_sdist(lock, "crucible-kit")

    assert f"crucible-kit=={version}" in held
    assert url.startswith("https://files.pythonhosted.org/") and len(digest) == 64
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    assert "python3 /tmp/library_pages.py uv.lock crucible-kit docs/crucible" in dockerfile


def test_the_support_agent_is_sent_to_pages_by_the_path_the_image_gives_them() -> None:
    support = ROOT / "packages/impi/src/impi/builtin_agents/agents/support"
    text = "\n".join(path.read_text(encoding="utf-8") for path in support.rglob("*.md"))
    named = set(re.findall(r"\$IMPI_ROOT/docs/crucible/([a-z-]+\.md)", text))

    assert named and "$CRUCIBLE_ROOT/docs" not in text
    # Checked against the pages themselves where `make library-pages` has put
    # those of the version held now.
    fetched = ROOT / "docs" / "crucible"
    marker = fetched / ".library-version"
    held = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["constraint-dependencies"]
    if marker.is_file() and marker.read_text(encoding="utf-8").strip() in held:
        assert not [page for page in named if not (fetched / page).is_file()]

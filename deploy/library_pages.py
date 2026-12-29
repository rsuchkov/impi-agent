#!/usr/bin/env python3
"""Put the pages of the library the engine is built on beside the engine's own.

    library_pages.py uv.lock crucible-kit docs/crucible

The library is installed from an index and its wheel carries code, not pages;
its source distribution has them, in ``docs/``. This takes the source
distribution of the version uv.lock names, checks it against the hash the lock
holds, and writes its ``docs/`` out — so the pages an agent reads are those of
the version the engine runs on, and the bytes are the ones the lock vouches
for. Standard library only: it runs while an image is built.

The destination is replaced only if an earlier run of this script made it
(it leaves ``.library-version`` there); anything else in its place is refused.
The pages are written beside it and moved into place whole, so a run that was
interrupted leaves nothing the next one trips over; where the locked version
is there already, nothing is fetched.
"""

import hashlib
import io
import shutil
import sys
import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import tomllib

MARKER = ".library-version"
# A source distribution is a few megabytes; this is a bound, not an estimate.
MAX_BYTES = 64 * 1024 * 1024


def locked_sdist(lock: dict, name: str) -> tuple[str, str, str]:
    """The version, the URL and the sha256 of the package's source distribution."""
    found = [package for package in lock.get("package", []) if package.get("name") == name]
    if len(found) != 1:
        raise SystemExit(f"uv.lock names {name!r} {len(found)} times; expected once")
    package = found[0]
    sdist = package.get("sdist", {})
    digest = sdist.get("hash", "")
    if "version" not in package or "url" not in sdist or not digest.startswith("sha256:"):
        raise SystemExit(f"uv.lock holds no source distribution with a sha256 for {name!r}")
    return package["version"], sdist["url"], digest.removeprefix("sha256:")


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise SystemExit(f"refusing to fetch {url!r}: not https")
    # Where a redirect leads is not checked: the lock's hash vouches for the bytes.
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            data = response.read(MAX_BYTES + 1)
    except OSError as error:
        raise SystemExit(f"cannot fetch {url}: {error}") from None
    if len(data) > MAX_BYTES:
        raise SystemExit(f"{url} is larger than {MAX_BYTES} bytes")
    return data


def pages_of(archive: bytes) -> dict[str, bytes]:
    """The regular files under ``<top directory>/docs/`` of a source distribution."""
    pages: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            parts = PurePosixPath(member.name).parts
            if len(parts) < 3 or parts[1] != "docs" or not member.isfile():
                continue
            if any(part in ("", ".", "..") for part in parts) or member.name.startswith("/"):
                raise SystemExit(f"refusing a path in the archive: {member.name!r}")
            source = tar.extractfile(member)
            if source is not None:
                pages["/".join(parts[2:])] = source.read()
    return pages


def write_library_pages(
    lock: dict, name: str, destination: Path, fetch: Callable[[str], bytes] = download
) -> str:
    """Write the pages of the locked version to ``destination``; the version."""
    version, url, digest = locked_sdist(lock, name)
    marker = f"{name}=={version}\n"
    if destination.is_symlink() or (destination.exists() and not (destination / MARKER).is_file()):
        raise SystemExit(f"{destination} exists and was not written by this script; not replacing it")
    if destination.exists() and (destination / MARKER).read_text(encoding="utf-8") == marker:
        return version
    archive = fetch(url)
    if hashlib.sha256(archive).hexdigest() != digest:
        raise SystemExit(f"{url} does not match the sha256 uv.lock holds for {name} {version}")
    pages = pages_of(archive)
    if not pages:
        raise SystemExit(f"the source distribution of {name} {version} has no docs/")
    # This script's own names, beside the destination: what an interrupted run
    # left under them is its to remove.
    new = destination.with_name(f".{destination.name}.new")
    old = destination.with_name(f".{destination.name}.old")
    for leftover in (new, old):
        if leftover.exists():
            shutil.rmtree(leftover)
    for relative, content in pages.items():
        target = new / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    (new / MARKER).write_text(marker, encoding="utf-8")
    if destination.exists():
        destination.rename(old)
    new.rename(destination)
    if old.exists():
        shutil.rmtree(old)
    return version


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: library_pages.py <uv.lock> <package> <destination>", file=sys.stderr)
        return 2
    with open(argv[0], "rb") as handle:
        lock = tomllib.load(handle)
    version = write_library_pages(lock, argv[1], Path(argv[2]))
    print(f"{argv[2]}: the pages of {argv[1]} {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

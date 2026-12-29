#!/usr/bin/env python3
"""Print one package of uv.lock as a pip requirement with its hashes.

    locked_requirement.py uv.lock crucible-kit
    -> crucible-kit==0.79.1 --hash=sha256:… --hash=sha256:…

For an image that takes a few files out of one package and none of what the
package depends on: the build installs exactly this line, with
``--no-deps --require-hashes``, so what is copied out of it is the version the
lock names and the bytes the lock vouches for. Standard library only — it runs
in a build stage that has nothing else.
"""

import sys

import tomllib


def locked_requirement(lock: dict, name: str) -> str:
    found = [package for package in lock.get("package", []) if package.get("name") == name]
    if len(found) != 1:
        raise SystemExit(f"uv.lock names {name!r} {len(found)} times; expected once")
    package = found[0]
    files = [*package.get("wheels", []), *([package["sdist"]] if "sdist" in package else [])]
    hashes = sorted({file["hash"] for file in files if "hash" in file})
    if "version" not in package or not hashes:
        raise SystemExit(f"uv.lock holds no version or no hashes for {name!r}: it is not taken from an index")
    return " ".join([f"{name}=={package['version']}", *(f"--hash={digest}" for digest in hashes)])


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: locked_requirement.py <uv.lock> <package>", file=sys.stderr)
        return 2
    with open(argv[0], "rb") as handle:
        lock = tomllib.load(handle)
    print(locked_requirement(lock, argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

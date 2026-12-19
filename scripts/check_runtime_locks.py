"""Each runtime lockfile agrees with its manifest and pins every package by hash.

The engine image installs its runtimes from ``deploy/<runtime>/package.json``
and the lockfile beside it (``npm ci --ignore-scripts``): pi and the browser
tool from ``deploy/pi``, the Claude Code and Codex ACP adapters from ``deploy/acp``. Run by
``make pi-lock`` / ``make acp-lock`` after a refresh and by the test suite: a
lock that lags its manifest makes ``npm ci`` fail at image build, which is
late; a lock entry with no integrity hash is a package npm would install
without checking.
"""

import json
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent.parent / "deploy"
# The runtimes with a manifest of their own, by the name their Makefile target
# and this script's arguments use.
MANIFESTS = ("pi", "acp")


def manifest_dir(name: str) -> Path:
    return DEPLOY_DIR / name


def lock_violations(directory: Path) -> list[str]:
    manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((directory / "package-lock.json").read_text(encoding="utf-8"))
    packages = lock.get("packages", {})
    found: list[str] = []
    fix = f"run `make {directory.name}-lock`"
    for name, wanted in manifest["dependencies"].items():
        entry = packages.get(f"node_modules/{name}")
        if entry is None:
            found.append(f"{directory.name}: {name} is in package.json but not in the lock — {fix}")
        elif entry.get("version") != wanted:
            found.append(
                f"{directory.name}: {name}: package.json pins {wanted}, the lock has {entry.get('version')} — {fix}"
            )
    for key, entry in packages.items():
        if key and not entry.get("link") and "integrity" not in entry:
            found.append(f"{directory.name}: {key} has no integrity hash in the lock")
    return found


def fill_integrity(directory: Path, fetch: Callable[[str], str] | None = None) -> list[str]:
    """Add the integrity hash of every lock entry that lacks one, from the
    registry. A runtime's own sibling packages arrive through its shrinkwrap
    without hashes; the registry has them. Returns what was filled."""
    fetch = fetch or _registry_integrity
    path = directory / "package-lock.json"
    lock = json.loads(path.read_text(encoding="utf-8"))
    filled: list[str] = []
    for key, entry in lock.get("packages", {}).items():
        if key and not entry.get("link") and "integrity" not in entry:
            name = entry.get("name") or key.split("node_modules/")[-1]
            spec = f"{name}@{entry['version']}"
            integrity = fetch(spec)
            if not integrity.startswith("sha512-"):
                raise RuntimeError(f"{spec}: the registry gave no sha512 integrity ({integrity!r})")
            entry["integrity"] = integrity
            filled.append(spec)
    if filled:
        path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return filled


def _registry_integrity(spec: str) -> str:
    """From the registry itself, so a host without npm (the Makefile's container
    fallback) can fill too."""
    name, _, version = spec.rpartition("@")
    url = f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@/')}/{version}"
    with urllib.request.urlopen(url, timeout=30) as response:
        return str(json.load(response)["dist"]["integrity"])


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    fill = "--fill" in args
    names = [arg for arg in args if arg != "--fill"] or list(MANIFESTS)
    unknown = [name for name in names if name not in MANIFESTS]
    if unknown:
        print(f"✘ no runtime manifest for {', '.join(unknown)}; there are: {', '.join(MANIFESTS)}")
        return 2
    found: list[str] = []
    for name in names:
        directory = manifest_dir(name)
        if fill:
            for spec in fill_integrity(directory):
                print(f"{name}: integrity filled from the registry: {spec}")
        found += lock_violations(directory)
    for line in found:
        print(f"✘ {line}")
    if not found:
        print(f"runtime locks OK ({', '.join(names)})")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())

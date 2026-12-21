"""The runtimes come from lockfiles, with scripts ignored: pi and the browser tool in
both images, the Claude Code ACP adapter in the engine's."""

import re
from pathlib import Path

from scripts.check_runtime_locks import MANIFESTS, lock_violations, main, manifest_dir

ROOT = Path(__file__).resolve().parent.parent
IMAGES = (ROOT / "deploy" / "Dockerfile", ROOT / "deploy" / "Dockerfile.agent")


def test_each_lock_resolves_its_manifests_pins_with_a_hash_for_everything() -> None:
    assert MANIFESTS == ("pi", "acp")
    for name in MANIFESTS:
        assert lock_violations(manifest_dir(name)) == [], name
    assert main([]) == 0 and main(["acp"]) == 0 and main(["codex"]) == 2


def test_the_engine_image_installs_the_adapter_from_its_lock_with_the_optional_binary() -> None:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY deploy/acp/package.json deploy/acp/package-lock.json /opt/acp/" in text
    acp = text.split("/opt/acp/", 1)[1]
    assert "npm ci --ignore-scripts" in acp and "--omit=optional" not in acp  # the native CLI is an optional dependency
    assert "ln -s /opt/acp/node_modules/.bin/claude-agent-acp /usr/local/bin/claude-agent-acp" in text
    assert "ENV DISABLE_TELEMETRY=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1" in text
    # The adapter's lock carries the platform binary for the image's platform.
    import json

    lock = json.loads((ROOT / "deploy" / "acp" / "package-lock.json").read_text(encoding="utf-8"))
    binary = lock["packages"]["node_modules/@anthropic-ai/claude-agent-sdk-linux-x64"]
    assert binary["optional"] is True and binary["os"] == ["linux"] and binary["cpu"] == ["x64"]
    # The agents' image does not carry it: a claude agent has no container of its own yet.
    assert "deploy/acp" not in (ROOT / "deploy" / "Dockerfile.agent").read_text(encoding="utf-8")


def test_antigravity_is_in_the_engine_image_only_when_asked_for_and_pinned() -> None:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    block = text.split("ARG WITH_ANTIGRAVITY=0", 1)[1].split("\n\n", 1)[0]
    assert '[ "$WITH_ANTIGRAVITY" = 1 ] || exit 0' in block and "sha256sum -c -" in block
    assert len(re.findall(r"^ARG ANTIGRAVITY_SHA256_(?:AMD64|ARM64)=[0-9a-f]{64}$", block, re.MULTILINE)) == 2
    assert 'WITH_ANTIGRAVITY: "${WITH_ANTIGRAVITY:-0}"' in (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")


def test_both_images_install_from_the_lock_with_scripts_ignored() -> None:
    for dockerfile in IMAGES:
        text = dockerfile.read_text(encoding="utf-8")
        assert "COPY deploy/pi/package.json deploy/pi/package-lock.json" in text, dockerfile
        assert "npm ci --ignore-scripts" in text, dockerfile
        assert "npm install -g" not in text, dockerfile
        assert "ARG PI_VERSION" not in text, dockerfile


def test_telemetry_is_answered_in_the_images() -> None:
    for dockerfile in IMAGES:
        assert "ENV PI_TELEMETRY=0" in dockerfile.read_text(encoding="utf-8"), dockerfile


def test_every_base_image_is_pinned_by_digest() -> None:
    """A tag moves; a digest does not. Every FROM and every COPY --from of a
    registry image names one — the browser image already did."""
    for dockerfile in (*IMAGES, ROOT / "deploy" / "Dockerfile.ward", ROOT / "deploy" / "Dockerfile.browser"):
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            if line.startswith("FROM ") or "COPY --from=" in line:
                image = line.split("--from=")[1].split()[0] if "--from=" in line else line.split()[1]
                if "/" in image and ":" in image:  # a registry image, not a build stage
                    assert "@sha256:" in image, f"{dockerfile.name}: {image} is not pinned by digest"


def test_the_checker_names_a_lock_that_lags_the_manifest_and_a_hashless_entry(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    from scripts import check_runtime_locks

    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"a": "2.0.0", "b": "1.0.0"}}))
    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": {
        "": {},
        "node_modules/a": {"version": "1.0.0", "integrity": "sha512-x"},
        "node_modules/b": {"version": "1.0.0"},
    }}))
    found = check_runtime_locks.lock_violations(tmp_path)
    assert any(f"{tmp_path.name}: a: package.json pins 2.0.0, the lock has 1.0.0 — run `make {tmp_path.name}-lock`" in line for line in found)
    assert any("node_modules/b has no integrity hash" in line for line in found)
    assert len(found) == 2


def test_filling_takes_the_missing_hashes_from_the_registry_and_nothing_else(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    from scripts import check_runtime_locks

    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"a": "1.0.0"}}))
    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": {
        "": {},
        "node_modules/a": {"version": "1.0.0", "integrity": "sha512-kept"},
        "node_modules/a/node_modules/b": {"version": "2.0.0"},
    }}))
    asked: list[str] = []

    def fetch(spec: str) -> str:
        asked.append(spec)
        return "sha512-fromregistry"

    assert check_runtime_locks.fill_integrity(tmp_path, fetch) == ["b@2.0.0"]
    assert asked == ["b@2.0.0"]
    lock = json.loads((tmp_path / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/a/node_modules/b"]["integrity"] == "sha512-fromregistry"
    assert lock["packages"]["node_modules/a"]["integrity"] == "sha512-kept"
    assert check_runtime_locks.lock_violations(tmp_path) == []


def test_the_registry_lookup_needs_no_npm(monkeypatch) -> None:
    """The Makefile falls back to a container when the host has no npm; the
    fill that follows must not need it either."""
    import io
    import json

    from scripts import check_runtime_locks

    asked: list[str] = []

    def urlopen(url: str, timeout: float):
        asked.append(url)
        return io.BytesIO(json.dumps({"dist": {"integrity": "sha512-x"}}).encode())

    monkeypatch.setattr(check_runtime_locks.urllib.request, "urlopen", urlopen)
    assert check_runtime_locks._registry_integrity("@earendil-works/pi-ai@0.85.1") == "sha512-x"
    assert asked == ["https://registry.npmjs.org/@earendil-works/pi-ai/0.85.1"]


def test_the_agent_image_carries_the_confinement_launcher() -> None:
    text = (ROOT / "deploy" / "Dockerfile.agent").read_text(encoding="utf-8")
    assert "confinement/launcher.py /app/confinement/launcher.py" in text
    assert "RUNTIME_RELAY_LAUNCHER=/app/confinement/launcher.py" in text


def test_fd_comes_from_its_release_checked_not_from_debian() -> None:
    """Debian bookworm's fd 8.6 lacks a flag pi 0.85 passes, which broke pi's
    `find`; the images install a pinned release and verify its checksum."""
    for dockerfile in IMAGES:
        text = dockerfile.read_text(encoding="utf-8")
        assert "fd-find" not in text, dockerfile
        assert "ARG FD_VERSION=" in text and "sha256sum -c -" in text, dockerfile

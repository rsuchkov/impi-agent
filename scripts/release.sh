#!/usr/bin/env bash
# Cut a release: bump the single project version, tag, push.
#
#   scripts/release.sh <major|minor|patch|X.Y.Z> [--no-verify] [--no-push]
#
# The VERSION file at the repo root is the source of truth; every package's
# pyproject is kept in lockstep and the annotated tag vX.Y.Z is what the
# installer and `impi update` discover (sort -V over v* tags). SemVer 0.x:
# MINOR = features/breaking, PATCH = fixes.
#
# The library the applications are built on is released from its own
# repository, on its own numbers: a release here ships the version the root
# pyproject.toml holds it to (`[tool.uv] constraint-dependencies`), and says
# in the changelog when that version changed.

set -euo pipefail

REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_DIR"

BUMP=${1:-}
VERIFY=1
PUSH=1
shift || true
while [ $# -gt 0 ]; do
    case "$1" in
        --no-verify) VERIFY=0; shift ;;
        --no-push) PUSH=0; shift ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done
[ -n "$BUMP" ] || { echo "usage: release.sh <major|minor|patch|X.Y.Z> [--no-verify] [--no-push]" >&2; exit 2; }

[ -z "$(git status --porcelain)" ] || { echo "working tree is dirty" >&2; exit 1; }
BRANCH=$(git rev-parse --abbrev-ref HEAD)
[ "$BRANCH" = main ] || { echo "releases are cut from main (on: $BRANCH)" >&2; exit 1; }

CURRENT=$(cat VERSION)
IFS=. read -r MAJ MIN PAT <<EOF
$CURRENT
EOF
case "$BUMP" in
    major) NEW="$((MAJ + 1)).0.0" ;;
    minor) NEW="$MAJ.$((MIN + 1)).0" ;;
    patch) NEW="$MAJ.$MIN.$((PAT + 1))" ;;
    [0-9]*.[0-9]*.[0-9]*) NEW=$BUMP ;;
    *) echo "bad bump: $BUMP" >&2; exit 2 ;;
esac
git rev-parse -q --verify "refs/tags/v$NEW" >/dev/null && { echo "tag v$NEW already exists" >&2; exit 1; }

# Release notes gate: an Unreleased section must actually say something.
CHANGELOG=CHANGELOG.md
NOTES=$(awk '/^## Unreleased/{f=1; next} /^## /{f=0} f' "$CHANGELOG" \
    | grep -v '^[[:space:]]*$' | grep -v '_Nothing yet._' || true)
[ -n "$NOTES" ] || {
    echo "$CHANGELOG 'Unreleased' is empty — write the release notes first" >&2
    exit 1
}

# The library this release ships: the one version the root pyproject.toml
# holds it to. A pre-release there was for proving a version, not for shipping.
LIBRARY=$(python3 - <<'EOF'
import tomllib

with open("pyproject.toml", "rb") as file:
    constraints = tomllib.load(file).get("tool", {}).get("uv", {}).get("constraint-dependencies", [])
held = [item.removeprefix("crucible-kit==") for item in constraints if item.startswith("crucible-kit==")]
print(held[0] if len(held) == 1 else "")
EOF
)
[ -n "$LIBRARY" ] || { echo "pyproject.toml does not hold crucible-kit to one version" >&2; exit 1; }
if ! printf '%s' "$LIBRARY" | grep -Eq '^[0-9]+(\.[0-9]+)*$'; then
    echo "crucible-kit is held to $LIBRARY, which is not a release — pin the release first" >&2
    exit 1
fi

if [ "$VERIFY" = 1 ]; then
    # On the pinned release, whatever checkout `make dev-crucible` left in —
    # and by the lock as it is committed: a stale one is a reason to stop.
    uv sync --all-extras --locked --quiet
    make lint
    make test
fi

# Every package in the workspace, found rather than listed: a new package must
# not be able to stay behind on an old version because someone forgot this line.
PACKAGES=$(ls -d packages/*/pyproject.toml)
# From here files change: whatever ends the script before the commit — a
# failure, a refusal below, Ctrl-C — puts them back, so a run that stopped
# can simply be run again. (The environment keeps the stamped number until
# the next `uv sync`.)
put_back() {
    # shellcheck disable=SC2086  # the list is a list: splitting is intended
    git checkout HEAD -- VERSION "$CHANGELOG" $PACKAGES uv.lock
}
trap put_back EXIT

# Stamp the notes: Unreleased -> v$NEW with today's date, fresh placeholder on
# top.
python3 - "$CHANGELOG" "$NEW" "$(date +%Y-%m-%d)" <<'EOF'
import sys
path, version, date = sys.argv[1:4]
text = open(path, encoding="utf-8").read()
marker, placeholder = "## Unreleased", "_Nothing yet._"
assert marker in text, f"{path} has no Unreleased section"
head, _, rest = text.partition(marker)
notes, section, older = rest.partition("\n## ")
text = f"{head}{marker}\n\n{placeholder}\n\n## v{version} — {date}{notes}{section}{older}"
open(path, "w", encoding="utf-8").write(text)
EOF

printf '%s\n' "$NEW" > VERSION
for f in $PACKAGES; do
    python3 - "$f" "$NEW" <<'EOF'
import re, sys
path, version = sys.argv[1], sys.argv[2]
text = open(path).read()
text, n = re.subn(r'(?m)^version = "[^"]+"$', f'version = "{version}"', text, count=1)
assert n == 1, f"no version line in {path}"
open(path, "w").write(text)
EOF
done
uv lock --quiet
# A release moves the numbers of the packages here and nothing else in the
# lock: what comes from an index — a version, its files, their hashes — stays
# what was reviewed when the lock last changed. The images install by those
# hashes, so a lock that picked up something new here would ship it unread.
if ! python3 - <<'EOF'
import subprocess
import tomllib


def from_index(text):
    return {
        (p["name"], p.get("version")): p for p in tomllib.loads(text)["package"] if "registry" in p.get("source", {})
    }


before = from_index(subprocess.run(["git", "show", "HEAD:uv.lock"], check=True, capture_output=True, text=True).stdout)
after = from_index(open("uv.lock", encoding="utf-8").read())
changed = sorted({name for name, version in before.keys() | after.keys() if before.get((name, version)) != after.get((name, version))})
if changed:
    raise SystemExit(
        "uv lock changed what comes from the index: " + ", ".join(changed)
        + " — run uv lock, review and commit it on its own, then release"
    )
EOF
then
    exit 1
fi
# What the packages report at runtime has to be the number just stamped: they
# read it from their installed metadata, so a stale install would ship a lie
# and nothing else would notice until someone asked a running engine.
uv sync --all-extras --quiet
reported=$(uv run --no-sync python -c "import impi; print(impi.__version__)")
if [ "$reported" != "$NEW" ]; then
    echo "impi reports version $reported after stamping $NEW; aborting" >&2
    exit 1
fi

# shellcheck disable=SC2086  # the list is a list: splitting is intended
git add VERSION "$CHANGELOG" $PACKAGES uv.lock
git commit -m "release v$NEW"
trap - EXIT
git tag -a "v$NEW" -m "impi v$NEW"
echo "tagged v$NEW"
if [ "$PUSH" = 1 ]; then
    # Both or neither: a tag that arrived without its commit on main is a
    # release of something main does not have.
    git push --atomic origin main "v$NEW"
    echo "pushed"
else
    echo "not pushed (--no-push); run: git push --atomic origin main v$NEW"
fi

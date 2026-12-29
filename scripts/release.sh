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
# Two changelogs are stamped with the version: the applications' at the root
# and the library's own (packages/crucible). A release needs notes in one of
# them; the other, when it has none, says so under the same version.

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
CHANGELOGS="CHANGELOG.md packages/crucible/CHANGELOG.md"
# shellcheck disable=SC2086  # the list is a list: splitting is intended
NOTES=$(awk 'FNR==1{f=0} /^## Unreleased/{f=1; next} /^## /{f=0} f' $CHANGELOGS \
    | grep -v '^[[:space:]]*$' | grep -v '_Nothing yet._' || true)
[ -n "$NOTES" ] || {
    echo "the 'Unreleased' sections of $CHANGELOGS are empty — write the release notes first" >&2
    exit 1
}

if [ "$VERIFY" = 1 ]; then
    make lint
    make test
fi

# Stamp the notes: Unreleased -> v$NEW with today's date, fresh placeholder on
# top. A changelog with nothing to tell says that under the version.
for f in $CHANGELOGS; do
    python3 - "$f" "$NEW" "$(date +%Y-%m-%d)" <<'EOF'
import sys
path, version, date = sys.argv[1:4]
text = open(path).read()
marker, placeholder = "## Unreleased", "_Nothing yet._"
assert marker in text, f"{path} has no Unreleased section"
head, _, rest = text.partition(marker)
notes, section, older = rest.partition("\n## ")
if notes.strip() in ("", placeholder):
    notes = "\n\n_No changes in this release._\n"
text = f"{head}{marker}\n\n{placeholder}\n\n## v{version} — {date}{notes}{section}{older}"
open(path, "w").write(text)
EOF
done

printf '%s\n' "$NEW" > VERSION
# Every package in the workspace, found rather than listed: a new package must
# not be able to stay behind on an old version because someone forgot this line.
PACKAGES=$(ls -d packages/*/pyproject.toml)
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
# What the packages report at runtime has to be the number just stamped: they
# read it from their installed metadata, so a stale install would ship a lie
# and nothing else would notice until someone asked a running engine.
uv sync --all-extras --quiet
for pkg in crucible impi; do
    reported=$(uv run --no-sync python -c "import $pkg; print($pkg.__version__)")
    if [ "$reported" != "$NEW" ]; then
        echo "$pkg reports version $reported after stamping $NEW; aborting" >&2
        # shellcheck disable=SC2086  # the list is a list: splitting is intended
        git checkout -- VERSION $CHANGELOGS $PACKAGES uv.lock
        exit 1
    fi
done

# shellcheck disable=SC2086  # the list is a list: splitting is intended
git add VERSION $CHANGELOGS $PACKAGES uv.lock
git commit -m "release v$NEW"
git tag -a "v$NEW" -m "impi v$NEW"
echo "tagged v$NEW"
if [ "$PUSH" = 1 ]; then
    git push --follow-tags
    echo "pushed"
else
    echo "not pushed (--no-push); run: git push --follow-tags"
fi

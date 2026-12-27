#!/usr/bin/env bash
# Checks that the checked-out commit may be published under a version tag and prints the version.
#
#   check-release-tag.sh vX.Y.Z
#
# Needs the history of main (origin/main) and `gh` with GH_TOKEN. Run from the repository root.
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 vX.Y.Z" >&2
  exit 2
fi

fail() {
  echo "::error::$*" >&2
  exit 1
}

sha=$(git rev-parse HEAD)
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' backend/pyproject.toml)
[ "$1" = "v$version" ] || fail "The tag is $1, but backend/pyproject.toml says version $version."
git merge-base --is-ancestor "$sha" origin/main || fail "$sha is not on main."

ci=$(gh run list --workflow ci.yml --branch main --event push --commit "$sha" --limit 1 \
  --json status,conclusion --jq '.[0] | if . == null then "not run" elif .status != "completed" then "not finished" else .conclusion end')
[ "$ci" = success ] || fail "CI on main for $sha: $ci. Re-run this workflow once CI has passed."

echo "$version"

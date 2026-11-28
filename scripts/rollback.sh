#!/usr/bin/env bash
# Remove the Dispatching-Spawn patch commits, returning the checkout to the
# pinned baseline.
#
# Usage: ./scripts/rollback.sh [HERMES_ROOT]     (default: ~/.hermes/hermes-agent)
set -euo pipefail

HERMES_ROOT="${1:-$HOME/.hermes/hermes-agent}"
BASE_COMMIT="8fc0374447313e276f6b9a2764bfc750190c966a"

cd "$HERMES_ROOT"

# A half-applied series (git am failed midway): abort it first.
if [ -d "$(git rev-parse --git-dir)/rebase-apply" ]; then
  git am --abort
  echo "Aborted a half-applied patch series."
fi

HEAD="$(git rev-parse HEAD)"
if [ "$HEAD" = "$BASE_COMMIT" ]; then
  echo "Already at the baseline; nothing to roll back."
  exit 0
fi
if git merge-base --is-ancestor "$BASE_COMMIT" "$HEAD"; then
  echo "Rolling back $HERMES_ROOT to baseline $BASE_COMMIT ..."
  git reset --hard "$BASE_COMMIT"
  echo "Rolled back. Restart the Hermes gateway to load the stock code."
  echo "NOTE: any commits made after the patch were applied are also discarded by this reset;"
  echo "      inspect 'git reflog' if that was not what you wanted."
  exit 0
fi
echo "ERROR: HEAD $HEAD is not a descendant of baseline $BASE_COMMIT;" >&2
echo "       the checkout diverged. Inspect manually instead of resetting." >&2
exit 1

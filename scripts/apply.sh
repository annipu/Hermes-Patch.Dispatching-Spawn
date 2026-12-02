#!/usr/bin/env bash
# Apply the Dispatching-Spawn patch series to a Hermes checkout.
#
# Usage: ./scripts/apply.sh [HERMES_ROOT]     (default: ~/.hermes/hermes-agent)
#
# Fail-closed: refuses to run unless the checkout is exactly the pinned
# baseline with clean target files, and verifies every patched file's
# SHA-256 against patches/manifest.json after applying.
set -euo pipefail

HERMES_ROOT="${1:-$HOME/.hermes/hermes-agent}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
BASE_COMMIT="8fc0374447313e276f6b9a2764bfc750190c966a"
TARGET_FILES="hermes_cli/kanban_db_dispatch.py hermes_cli/kanban_session_route.py \
hermes_cli/kanban_precompress.py gateway/session_kanban.py gateway/session_managed_worker.py \
gateway/session_ingress.py gateway/kanban_watchers.py gateway/kanban_maintenance.py"

if [ ! -d "$HERMES_ROOT/.git" ]; then
  echo "ERROR: $HERMES_ROOT is not a git checkout of Hermes" >&2
  exit 1
fi

cd "$HERMES_ROOT"
HEAD="$(git rev-parse HEAD)"
if [ "$HEAD" != "$BASE_COMMIT" ]; then
  echo "ERROR: expected baseline $BASE_COMMIT (v0.23.4), found $HEAD" >&2
  echo "       Hermes has moved; the patch must be re-adapted to the new baseline first." >&2
  exit 1
fi
if ! git diff --quiet -- $TARGET_FILES; then
  echo "ERROR: target files have local modifications; commit or stash them first" >&2
  git diff --stat -- $TARGET_FILES >&2 || true
  exit 1
fi

echo "Applying patch series to $HERMES_ROOT ..."
git am "$REPO"/patches/*.patch

echo "Verifying ..."
python3 "$REPO/scripts/verify.py" --hermes-root "$HERMES_ROOT" --manifest "$REPO/patches/manifest.json"

echo
echo "Patch applied. Restart the Hermes gateway so the patched code is loaded."
echo "Rollback any time with: $REPO/scripts/rollback.sh \"$HERMES_ROOT\""

#!/usr/bin/env bash
# Headless self-update (called from the web UI / nightly auto-update). No sudo needed.
set -euo pipefail
export LC_ALL=C.UTF-8  # tools parse command output; keep it untranslated
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
echo "Current version: $(git rev-parse --short HEAD) on $(git rev-parse --abbrev-ref HEAD)"
git fetch --quiet origin
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "Local modifications found – stashing them (git stash list to recover)."
  git stash push -q -m "kitt auto-update $(date -Iseconds)"
fi
git pull --ff-only
echo "Now at: $(git rev-parse --short HEAD)"
bash "$REPO/deploy/install.sh" --app-only

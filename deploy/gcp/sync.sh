#!/usr/bin/env bash
# Quiver — one-command deploy of your latest code to the running GCP box, from your laptop.
#
#   ./deploy/gcp/sync.sh               # push, run update.sh
#
# The box pulls from GitHub, so this (1) pushes your current branch (no-op if already pushed),
# then (2) pipes deploy/gcp/update.sh over IAP SSH and runs it as root on the box: ff-only pull,
# conditional dep reinstall + systemd reload, unit-test gate, timer restart. Piping the local
# script means it works even on the very first run, before the box has this file.
#
# NOTE: only COMMITTED + PUSHED code deploys — uncommitted working-tree changes are not sent.
set -euo pipefail

ZONE="${QUIVER_ZONE:-us-central1-a}"
INSTANCE="${QUIVER_INSTANCE:-quiver}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

BR="$(git rev-parse --abbrev-ref HEAD)"
[ "$BR" = "main" ] || echo "WARNING: you're on '$BR', but the box tracks origin/main — it will only pull main."

# Pre-push gate. `git commit -am` stages only tracked files, so a commit can reference a file it
# does not contain, and the box then runs broken code: update.sh merges BEFORE its healthcheck.
# It runs BEFORE the unpushed-commits test because the `else` branch below still updates the box.
GUARD_PY=".venv/bin/python"; [ -x "$GUARD_PY" ] || GUARD_PY="python3"
if [ "${QUIVER_SKIP_REFS_CHECK:-}" = "1" ]; then
  echo "==> WARNING: skipping the untracked-reference gate (QUIVER_SKIP_REFS_CHECK=1)"
else
  # `|| rc=$?` keeps set -e from aborting here before the remedy text prints.
  # --rev HEAD, not the working tree: the box pulls a COMMIT, so an uncommitted edit must not
  # block a deploy. tests/run_e2e.sh checks the working tree.
  rc=0; "$GUARD_PY" tests/check_tracked_refs.py --rev HEAD || rc=$?
  if [ "$rc" -eq 1 ]; then
    echo
    echo "REFUSING TO DEPLOY — tracked code references a file git is not carrying (above)."
    echo "The box would pull the reference without the file."
    echo "  fix   : git add <path>          (if it ships)  — or delete the reference (if it doesn't)"
    echo "  bypass: QUIVER_SKIP_REFS_CHECK=1 ./deploy/gcp/sync.sh   (emergency only)"
    exit 1
  elif [ "$rc" -ne 0 ]; then
    # Exit 2 = the check could not run. It must not read as a pass.
    echo
    echo "REFUSING TO DEPLOY — the untracked-reference gate could not run (exit $rc, above)."
    echo "  bypass: QUIVER_SKIP_REFS_CHECK=1 ./deploy/gcp/sync.sh   (emergency only)"
    exit 1
  fi
fi

if [ -n "$(git log "origin/$BR..$BR" --oneline 2>/dev/null)" ]; then
  echo "==> pushing unpushed commits on $BR to origin"
  git push origin "$BR"
else
  echo "==> $BR already pushed to origin (nothing to push)"
fi

echo "==> updating the box ($INSTANCE, $ZONE) over IAP — this runs update.sh as root there"
gcloud compute ssh "$INSTANCE" --zone "$ZONE" --tunnel-through-iap \
  --command="sudo bash -s" < "$REPO_ROOT/deploy/gcp/update.sh"

#!/usr/bin/env bash
# Reap idle teacher workspaces left behind by a dispatch cycle.
#
# WHY THIS EXISTS
#   The School Loop workflow (cron */5, 60-minute job timeout, so several
#   cycles overlap on one Mac) dispatches teachers through
#   `issue_bridge --once`. Each dispatch boots a `teacher-<role>-<repo>`
#   workspace in Orca. When the job ends — or is cancelled by the next
#   overlapping cycle — nothing releases those workspaces: Orca's login PTYs
#   stay alive with their cwd inside the workspace, so the periodic janitor
#   (src/tools/worktree_gc.py) keeps every one of them with the reason
#   "a live process has cwd inside it" and removes nothing. The pile then
#   grows by a few workspaces per cycle (measured 2026-12-12/13: 20 leaked
#   workspaces, 40 orphaned login shells, suffix spray teacher-cto-...-2 .. -6).
#
# WHAT IT DOES
#   For each teacher workspace: close ALL Orca terminals in it, then remove
#   the workspace through Orca's own CLI. Both steps are required: removing a
#   workspace whose PTY is still alive leaves the PTY behind, and a live PTY
#   is exactly what blocks the janitor from ever reaping it.
#
#   orca terminal close --worktree path:<abs> --all   -> {closed:N, stopped:N}
#   orca worktree rm --worktree path:<abs>             -> removed:true
#
# RAILS (every one must hold; anything else is skipped, never forced)
#   1. clean working tree                       (never force)
#   2. branch merged into origin/main           (never force)
#   3. no worker process (python/node/crew) has a cwd inside it — a live
#      worker means a concurrent cycle is USING it
#   4. untouched for REAP_GRACE_MINUTES (default 30) — a workspace created
#      minutes ago may belong to the cycle that is running right now
#   5. removal goes through Orca's CLI only. Raw `git worktree remove`
#      desyncs Orca's registry from disk.
#
# Usage:  scripts/reap_teacher_workspaces.sh [--dry-run]
# Env:    REAP_GRACE_MINUTES (default 30), ORCA_WORKSPACE_ROOT,
#         REPO_PATH, DRY_RUN (1 = preview, deletes nothing)
#
# DRY_RUN=1 and --dry-run are equivalent: both print what WOULD be removed
# and delete nothing.
# Exit:   0 always (advisory cleanup; it must never fail a cycle).
set -uo pipefail

GRACE_MINUTES="${REAP_GRACE_MINUTES:-30}"
WORKSPACE_ROOT="${ORCA_WORKSPACE_ROOT:-$HOME/orca/workspaces/school-core}"
REPO="${REPO_PATH:-$(cd "$(dirname "$0")/.." && pwd)}"
# Dry run selects a preview that deletes nothing. BOTH spellings are honoured:
# the DRY_RUN=1 environment variable and the --dry-run argument. The env var
# used to be ignored (the assignment below clobbered it), so
# `DRY_RUN=1 bash reap_teacher_workspaces.sh` deleted live workspaces while
# looking like a preview.
# Lower-case first so ANY truthy spelling is honoured. A mixed-case value such
# as `YeS` or `TrUe` used to fall through to the removal branch and delete.
DRY_RUN="$(printf '%s' "${DRY_RUN:-0}" | tr '[:upper:]' '[:lower:]')"
case "$DRY_RUN" in
  1 | true | yes) DRY_RUN=1 ;;
  *) DRY_RUN=0 ;;
esac
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

removed=0
skipped=0
failed=0

# Never reap the NEWEST workspace per teacher role. The cycles overlap (cron
# */5, 60-minute job timeout), so the newest workspace for a role belongs to
# the cycle that is running right now; the older ones are leftovers from cycles
# that ended. Reaping those older ones is what stops the pile from growing.
newest_for_role() {
  ls -1dt "$WORKSPACE_ROOT/$1"* 2>/dev/null | head -1
}

for W in "$WORKSPACE_ROOT"/teacher-*; do
  [ -d "$W" ] || continue

  role=$(basename "$W" | cut -d- -f1-2)
  newest=$(newest_for_role "$role")
  if [ -n "$newest" ] && [ "$W" = "$newest" ]; then
    echo "reap: skip newest-in-role $W"
    skipped=$((skipped + 1))
    continue
  fi

  # rail 1: clean tree
  dirty=$(git -C "$W" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
  if [ "$dirty" != "0" ]; then
    echo "reap: skip dirty($dirty) $W"
    skipped=$((skipped + 1))
    continue
  fi

  # rail 2: merged into origin/main
  if ! git -C "$W" merge-base --is-ancestor HEAD origin/main 2>/dev/null; then
    echo "reap: skip unmerged $W"
    skipped=$((skipped + 1))
    continue
  fi

  # rail 4: grace window on the workspace's last activity
  pointer="$W/.git"
  if [ -f "$pointer" ]; then
    pointer_dir=$(dirname "$pointer")
  else
    pointer_dir="$W"
  fi
  # Portable mtime: BSD `stat -f %m` (macOS) vs GNU `stat -c %Y` (Linux).
  # On GNU, `stat -f` means --file-system and prints a `File: "..."` line
  # instead of a number, which then breaks the arithmetic below under set -u.
  case "$(uname -s)" in
    Darwin) touched=$(stat -f %m "$pointer_dir" 2>/dev/null) ;;
    *) touched=$(stat -c %Y "$pointer_dir" 2>/dev/null) ;;
  esac
  # Fail CLOSED: if the mtime cannot be read as a number we do not know the
  # workspace's age, so it is NOT eligible for removal. Substituting 0 would
  # make an undated workspace look epoch-old and let it pass the grace rail.
  case "$touched" in
    '' | *[!0-9]*)
      echo "reap: skip undated $W"
      skipped=$((skipped + 1))
      continue
      ;;
  esac
  age_min=$(( ( $(date +%s) - touched ) / 60 ))
  if [ "$age_min" -lt "$GRACE_MINUTES" ]; then
    echo "reap: skip fresh(${age_min}m < ${GRACE_MINUTES}m) $W"
    skipped=$((skipped + 1))
    continue
  fi

  # rail 3: no real worker holds a cwd inside it
  workers=""
  for p in $(lsof -w -d cwd -Fpn 2>/dev/null | awk -v W="$W" '
        /^p/ { pid = substr($0, 2) }
        /^n/ { if (substr($0, 2) == W) print pid }'); do
    cmd=$(ps -p "$p" -o command= 2>/dev/null)
    case "$cmd" in
      *zsh* | *login* | *orca-t*) ;;
      *) workers="$workers ${p}:${cmd:0:60}" ;;
    esac
  done
  if [ -n "$workers" ]; then
    echo "reap: skip in-use $W ::$workers"
    skipped=$((skipped + 1))
    continue
  fi

  if [ "$DRY_RUN" = "1" ]; then
    echo "reap: would remove $W"
    continue
  fi

  # close ALL terminals in the workspace first: a live PTY is what stops the
  # janitor from ever reaping this workspace.
  orca terminal close --worktree "path:$W" --all >/dev/null 2>&1
  if orca worktree rm --worktree "path:$W" >/dev/null 2>&1; then
    echo "reap: removed $W"
    removed=$((removed + 1))
  else
    echo "reap: FAILED $W"
    failed=$((failed + 1))
  fi
done

# Pruning stale worktree admin entries mutates state, so a dry run must not do
# it -- preview mode deletes nothing, including stale metadata.
if [ "$DRY_RUN" != "1" ]; then
  git -C "$REPO" worktree prune >/dev/null 2>&1 || true
fi
echo "reap: removed=$removed skipped=$skipped failed=$failed grace=${GRACE_MINUTES}m"
exit 0

#!/usr/bin/env bash
# Remove a workspace: every linked worktree first, from its own source repo, then
# the directory itself.
#
# Runs check-landed.sh first and refuses on anything it does not call SAFE. That
# refusal is the point of the script -- `rm -rf` on a workspace is one keystroke
# and takes unpushed commits with it.
#
# Usage: remove-workspace.sh [--dry-run] [--force] <workspace-dir>
# Exit:  0 removed, 1 refused, 2 usage.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dry=0
force=0
ws=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;;
    --force) force=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    -*) echo "unknown flag: $1" >&2; exit 2 ;;
    *) [ -z "$ws" ] || {
         echo "unexpected extra argument: $1" >&2
         echo "This removes things; a stray argument is a typo, not a second target." >&2
         exit 2
       }
       ws="$1" ;;
  esac
  shift
done

[ -n "$ws" ] || { echo "usage: remove-workspace.sh [--dry-run] [--force] <workspace-dir>" >&2; exit 2; }
[ -d "$ws" ] || { echo "no such workspace: $ws" >&2; exit 2; }
ws="$(cd "$ws" && pwd)"

if [ "$force" = 1 ]; then
  echo "--force: skipping the landed check entirely."
else
  if ! "$here/check-landed.sh" "$ws"; then
    echo
    echo "REFUSING to remove $ws -- see the verdicts above."
    echo "Something here would be lost. Show the user what, and re-run with --force"
    echo "only once they confirm it is disposable. --force is a decision, not a retry."
    exit 1
  fi
  echo
fi

# Default branch as this repo understands it. origin/HEAD is a local ref, so
# this needs no network; when it is missing (a clone made with --no-checkout, or
# an older git) fall back to asking the remote, then to the usual names.
default_branch() {
  local d
  if d=$(git symbolic-ref --quiet refs/remotes/origin/HEAD 2>/dev/null); then
    echo "${d#refs/remotes/origin/}"; return
  fi
  # `git remote show` prints "(unknown)" when the remote HEAD is unset, which is
  # non-empty and would sail through every caller's test, so confirm the ref
  # actually exists before trusting it. This branch also hits the network, where
  # the symbolic-ref path above does not.
  if d=$(git remote show origin 2>/dev/null | sed -n 's/.*HEAD branch: //p') \
     && [ -n "$d" ] && git show-ref --quiet "refs/remotes/origin/$d"; then
    echo "$d"; return
  fi
  for d in main master trunk; do
    git show-ref --quiet "refs/remotes/origin/$d" && { echo "$d"; return; }
  done
  echo ""
}

# Remove through git, from each worktree's own source repo, so git prunes its
# administrative files instead of being left pointing at a path that is gone.
# It also refuses a dirty tree, which makes teardown double as a last check.
status=0
# Explicit empty assignment, not just `declare -a`: under `set -u` an array
# that was declared but never assigned still trips ${#arr[@]}, which is
# exactly the path a workspace with no worktrees left takes.
left_src=()
left_branch=()
for wt in "$ws"/*/; do
  [ -e "$wt/.git" ] || continue
  wt="${wt%/}"
  src=$(git -C "$wt" worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p')
  br=$(git -C "$wt" rev-parse --abbrev-ref HEAD 2>/dev/null)
  if [ -z "$src" ]; then
    echo "cannot find the source repo for $wt -- leaving it alone." >&2
    status=1
    continue
  fi
  if [ "$dry" = 1 ]; then
    echo "would: git -C $src worktree remove $wt"
    [ "$force" = 1 ] || { [ -n "$br" ] && [ "$br" != "HEAD" ] && echo "would: git -C $src branch -D $br"; }
    continue
  fi
  if git -C "$src" worktree remove "$wt"; then
    echo "removed: $(basename "$wt")"
    [ -n "$br" ] && [ "$br" != "HEAD" ] && { left_src+=("$src"); left_branch+=("$br"); }
  else
    echo "FAILED to remove $wt" >&2
    status=1
  fi
done

if [ "$dry" = 1 ]; then
  echo "would: rmdir $ws"
  exit 0
fi

[ "$status" = 0 ] || { echo "left $ws in place -- some worktrees survived." >&2; exit 1; }

# rmdir, never rm -rf: it fails loudly if anything unexpected is still in there
# (a stray file, a worktree that was never git's to begin with) instead of
# deleting it silently.
if rmdir "$ws" 2>/dev/null; then
  echo "removed: $ws"
else
  echo "worktrees are gone, but $ws is not empty:"
  ls -A "$ws" | sed 's/^/    /'
  echo "Look at what is left and remove it deliberately."
  exit 1
fi

# The work just landed, so every source repo these worktrees came from is now
# behind its remote -- that is what the landed check proved. This is the one
# moment it is known for certain rather than suspected, and refreshing-a-repo's
# gate would not fire again until somebody next reads that repo and remembers
# to. check-landed.sh has already fetched, so the remote-tracking refs are
# current and this is a local fast-forward.
#
# Only the boring case, the same rule repo-status.sh --pull uses: clean, on the
# default branch, behind and not ahead. Anything else is somebody's judgement
# call -- a parked branch, a dirty tree, a diverged history -- and moving it
# silently here is how work disappears.
refreshed=()
behindstill=()
for src in $(printf '%s\n' "${left_src[@]}" | sort -u); do
  db=$(cd "$src" 2>/dev/null && default_branch)
  [ -n "$db" ] || { behindstill+=("$src (cannot determine default branch)"); continue; }
  cur=$(git -C "$src" rev-parse --abbrev-ref HEAD 2>/dev/null)
  if [ "$cur" != "$db" ] || [ -n "$(git -C "$src" status --porcelain 2>/dev/null)" ]; then
    behindstill+=("$src (on '$cur'$([ -n "$(git -C "$src" status --porcelain 2>/dev/null)" ] && echo ', not clean'))")
    continue
  fi
  ahead=$(git -C "$src" rev-list --count "origin/$db..HEAD" 2>/dev/null || echo 0)
  behind=$(git -C "$src" rev-list --count "HEAD..origin/$db" 2>/dev/null || echo 0)
  [ "$behind" = "0" ] && continue
  if [ "$ahead" = "0" ] && git -C "$src" merge --ff-only "origin/$db" --quiet 2>/dev/null; then
    refreshed+=("$src ($behind commit(s))")
  else
    behindstill+=("$src ($behind behind, $ahead ahead)")
  fi
done

if [ ${#refreshed[@]} -gt 0 ]; then
  echo
  echo "Refreshed, now that the work has landed:"
  printf '    %s\n' "${refreshed[@]}"
fi
if [ ${#behindstill[@]} -gt 0 ]; then
  echo
  echo "Left alone -- these need a judgement call, see the refreshing-a-repo skill:"
  printf '    %s\n' "${behindstill[@]}"
fi

# Branches outlive their worktrees, and the obvious cleanup runs into the same
# ancestry blind spot the landed check exists to work around: `git branch -d`
# refuses a squash-merged branch as "not fully merged". The landed check above
# is the evidence -d cannot see, so -D is justified -- but only when that check
# actually ran. Under --force nothing proved the branch landed, so its commits
# are the last copy of the work and the branch is kept.
if [ ${#left_branch[@]} -gt 0 ]; then
  echo
  if [ "$force" = 1 ]; then
    echo "Branches kept -- --force skipped the landed check, so nothing proves"
    echo "their commits exist anywhere else. Delete them once you are sure:"
    for i in "${!left_branch[@]}"; do
      echo "    git -C ${left_src[$i]} branch -D ${left_branch[$i]}"
    done
  else
    for i in "${!left_branch[@]}"; do
      if git -C "${left_src[$i]}" branch -D "${left_branch[$i]}" >/dev/null 2>&1; then
        echo "deleted branch: ${left_branch[$i]} (in ${left_src[$i]})"
      else
        echo "could not delete branch ${left_branch[$i]} in ${left_src[$i]}" >&2
      fi
    done
  fi
fi

---
name: tearing-down-a-workspace
description: Use as soon as a workspace's work has landed — right after merging its branch or pull request, or when refreshing-a-repo reports a workspace whose pull request merged — and when a task is abandoned. Also use whenever deciding whether a branch has already landed, whether a worktree still holds unpushed work, or whether a workspace is safe to delete.
---

# Tearing down a workspace

Remove the worktrees through git, from each source repo, then the directory.
The hard part is not removal — it is knowing the work actually landed.

## Ancestry does not answer "did it land"

`git merge-base --is-ancestor` and `git branch --merged` answer *"is this exact
commit object reachable"*. That is false for every squash-merge, rebase-merge
and cherry-pick — i.e. for most of how work actually lands. Asking only that
question produces confident false negatives: an audit of 18 worktrees called
three already-shipped branches unmerged.

There are four tests, and you want the strongest evidence any of them finds:

| Test | Catches |
|---|---|
| `merge-base --is-ancestor HEAD origin/main` | fast-forward and merge commits |
| `git diff --quiet origin/main HEAD` (tree-identical) | **squash merges** |
| `git cherry origin/main HEAD` (patch-ids, all `-`) | rebases and cherry-picks |
| subjects and content compared by hand | a squash onto a branch that moved on |

## Do it

```
scripts/check-landed.sh <workspace>       # verdict per worktree, changes nothing
scripts/remove-workspace.sh --dry-run <workspace>
scripts/remove-workspace.sh <workspace>
```

`remove-workspace.sh` runs the check first and refuses anything not SAFE.

## Don't ask when it's safe, do ask when it isn't

Once the work has landed, run `remove-workspace.sh` without asking — that is
the default, not an offer to make. A SAFE verdict means nothing is lost.

When it refuses, something would be lost. Show the user the verdicts —
which files are uncommitted, untracked or ignored, which nested worktrees, which
loose files in the workspace root, which commits no test proved landed — and
ask. Re-run with `--force` only on their yes. `--force` skips the check and then
finishes the job: it removes nested worktrees from their own repos, removes
dirty worktrees, and deletes the loose files in the root. That makes it a
decision that the work is disposable, not a retry. It keeps the branches.

## Reading the verdicts

- **SAFE** — landed by one of the tests above. Pre-landing commits that exist on
  no remote are *expected* after a squash or rebase; they are not lost work.
- **DIRTY** — uncommitted or untracked files. Resolve deliberately; never
  `git stash` (`refs/stash` is one global stack shared across worktrees).
- **IGNORED FILES** — files git ignores, which `git status` never shows and
  `git worktree remove` deletes silently. This is where specs, plans and
  runbooks tend to live (`docs/superpowers` is ignored globally, `.lavish/`
  per repo). Only known-regenerable paths pass: `result` links,
  `node_modules`, `.direnv`, and mock-PR review directories
  (`.lavish/review-*/`).
- **NESTED WORKTREES** — a worktree under `.claude/worktrees/`; see below.
- **REVIEW BY HAND** — no test proved it landed. That is **not** proof it did
  not. Compare subjects against the default branch and check whether the code it
  adds is already there, then decide.

## Removal rules

- `git worktree remove`, never `rm -rf` — git prunes its own admin files, and it
  refuses a worktree with modified or untracked files. It does **not** refuse
  IGNORED ones, which is why `check-landed.sh` lists ignored files and looks for
  nested worktrees
  separately: `.claude/worktrees/` is ignored, so a worktree containing one
  reads as perfectly clean and would be deleted wholesale.
- Run it from the worktree's source repo under `~/repos`.
- `rmdir` the workspace, so leftovers surface instead of being deleted silently.

## The source repos are now behind

Work landing is exactly what makes `~/repos/<owner>/<repo>` stale, and teardown
is the one moment that is *known* rather than suspected — the landed verdict is
the evidence. `remove-workspace.sh` therefore fast-forwards each source repo it
removed a worktree from, and reports which.

Only the boring case: clean, on its default branch, behind and not ahead. A
parked branch, a dirty tree or a diverged history is somebody's judgement call
and is listed as left alone — see **refreshing-a-repo**.

## The branch outlives the worktree

Removing a worktree leaves its branch behind. Deleting that branch runs into the
same blind spot one step later: `git branch -d` uses ancestry, so on a
squash-merged branch it fails with **"the branch 'x' is not fully merged"** even
though every line of it is on `origin/main`.

`-D` is the correct answer *once check-landed.sh has said SAFE* — the check is
the evidence `-d` cannot see — so `remove-workspace.sh` deletes the branches
of the worktrees it removed. Under `--force` it keeps them and prints the
`-D` commands instead: nothing proved those commits exist anywhere else, and
the branch is now their last copy. Reaching for `-D` because `-d`
complained, without that evidence, is how unlanded work disappears.

The pushed branch goes too, unless the remote's copy has commits the local
branch does not — anything pushed after the landed check is unchecked work, so
that branch is reported and left alone. A remote branch the host already
deleted on merge is fine; there is nothing to do.

## Common mistakes

- Asking whether to tear down a workspace whose work has landed, or leaving it
  for later. Removal is the default; only a refusal is a question.
- Declaring a branch unmerged from `git branch --merged` alone.
- Treating post-squash local-only commits as unpushed work and refusing forever.
- Checking against a stale tracking ref — fetch **every** remote first;
  `@{u}..HEAD` trusts one possibly-stale ref and is meaningless with no upstream.

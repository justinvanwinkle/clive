# Worktree lifecycle

The `worktree` tool uses a captured call `cwd` to locate a repository. It never
changes the process directory or switches any checkout's branch.

## Actions and authorization

- `prepare` requires a branch and explicit base revision. It invokes configured
  `[worktrees].command` with `--no-shell`, `--no-install`, and `--base`. The
  `ws` helper owns fetch, branch selection, and worktree preparation. Branches
  cannot contain `/` or revision aliases. Worktrees follow the helper's sibling
  layout.
- `status` reports the expected worktree, its existence, branch commit, and
  workflow timing. It remains available after removal while the branch exists.
- `commit` requires a message and literal paths inside the expected worktree.
  It refuses unrelated staged paths. Unselected unstaged files remain unchanged.
  The tool creates a new commit and never amends or pushes.
- `integrate` requires the main checkout's expected `main` or `master` branch.
  Both source worktree and target checkout must be clean. An optional
  `expected_commit` rejects a source branch that changed since inspection.
  Git performs only a fast-forward merge. Divergence fails without resolving
  conflicts or changing branches. Resolve divergence in another worktree.
- `remove` requires a clean worktree and leaves its branch intact. It refuses
  live `ws` shell locks, the process or call directory, and active directory
  leases. A tool call protects its captured working directory until it finishes.
  A running child protects its current directory through an assignment lease
  that follows its saved directory state. Only the effective directory matters,
  not the child's base or older stack entries. Child completion releases that
  lease while preserving resumable state. Saved state without an active lease
  does not block removal, including state from completed or failed children.
  Removal blocks new admission while checking leases and deleting the worktree.
  Publishing a directory stack or child snapshot uses the same admission lock,
  so a push cannot race the final removal check. A pop validates its destination
  before publishing it and preserves the stack if that directory disappeared.
  An injected usage check can protect additional owners.
  Unknown or malformed active lease records, or directory state referenced by
  an active lease, fail conservatively rather than permitting removal.

`prepare` and `status` require no separate approval or `authorization` field.
For `commit`, `integrate`, and `remove`, the caller must supply `authorization`
equal to the action. This attests that the user authorized the action directly
or through the requested outcome. For example, a merge request can authorize
an in-scope commit followed by integration, but not worktree removal. The
field itself grants no permission.

## State and failures

The session owns persisted workflow start timestamps and in-memory monotonic
timers keyed by repository and branch. Timing starts at the first `prepare`
call's entry, before validation, Git checks, or `ws` preparation. Each result
reports action elapsed milliseconds. Workflow elapsed seconds are available
within that tool owner's process lifetime. A reloaded owner retains the UTC
start timestamp but reports unknown elapsed duration instead of inventing a
monotonic start time. Reopening an existing workflow does not restart its timer.

Git and `ws` receive argument arrays, not shell programs. Each subprocess uses
the configured explicit timeout. Cancellation and timeout kill the subprocess
group and reap it. Failed operations preserve exact merged subprocess bytes in
a terminal artifact. Rendering replays those bytes without rewriting controls.
Failures identify retained worktree paths when preparation already began, so a
caller can inspect partial effects. No forced cleanup hides failed operations.
Concurrent actions on one owner fail with a recoverable busy result instead of
waiting without a bound or interleaving repository mutations.

An unreleased lease whose Clive process exited remains uncertain: a subprocess
may still be running. Removal refuses that lease instead of assuming the
directory is unused. The error identifies its record. Inspect surviving
subprocesses and confirm their termination before explicitly removing that
record. Restart never deletes uncertain ownership evidence automatically.

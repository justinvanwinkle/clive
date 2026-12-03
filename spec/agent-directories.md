# Agent working directories

Each AI owns a base directory and an independent stack. The primary base is
Clive's launch directory. `pushd` adds a validated directory, `popd` removes the
top entry, and `pwd` reports the base, stack and effective directory. The slash
commands `/pushd PATH`, `/popd` and `/pwd` operate on the primary agent.
`/pwd` displays the base and stack as readable directory lines, not JSON.

A call's explicit `cwd` overrides the stack top, which overrides the base.
Relative overrides and pushed paths resolve against the agent's effective
directory. Overrides do not mutate the stack. Clive never changes process cwd.
Each tool call captures its absolute directory before instruction discovery and
background scheduling. Later stack changes cannot redirect admitted work.
Directory-sensitive calls hold a captured-directory lease for their lifetime.
Capturing and leasing a path does not check whether it exists. An operation
that needs the directory reports the error if it cannot use it.
The session acquires the lease before running a foreground call or admitting
a background job, using the captured directory and the bound tool's workspace
policy. The foreground caller releases its lease when execution returns. A
background call transfers its lease to the job registry. If no worker starts,
the registry releases it outside its lock.
Otherwise the worker releases it when it finishes, even if work fails before
the tool body starts. Worktree removal closes admission and refuses to delete a
directory referenced by an active call.
Job handles, process listings, and completion reports retain the captured
directory. Completion never substitutes the agent's newer default directory.
Child assignments also acquire a lease before background admission. The lease
remains through initialization and model requests, before the first child tool.

Every tool call receives `cwd` separately from its operation arguments. If
omitted, it defaults to the agent's current directory.
Local paths and subprocess roots resolve against the captured directory.
Remote tools that accept `cwd` receive the same absolute path. Missing
directories fail explicitly for operations that need a local directory, while
`pwd` and `popd` remain available to recover from a deleted stack top.
An absolute remote `cwd` does not require a matching local directory. Local
instruction discovery includes the captured root, even when a search omits
its paths. A remote `cwd` does not select local instruction scopes.

Before each model request, the request instructions include authoritative
directory state. This report does not accumulate in conversation history.
Instruction discovery uses the identical captured root before dispatch. Local
language tools use separate server owners for separate working directories,
including their process cwd and protocol workspace roots.

Each agent persists its initial base and stack atomically under its session
directory. Restart restores that state, including paths that were later removed,
rather than silently substituting a new base. A fork child receives a copy of
the primary stack at spawn time. A startup or empty child receives an empty
stack with the primary effective directory as its base. Children modify their
copies independently. Live child continuation retains state; directory-state
restoration does not restart interrupted workers across process restart.

Native command-output bytes, colors and controls remain unchanged.

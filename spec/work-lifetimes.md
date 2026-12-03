# Work lifetimes

Shutdown requests and confirmed worker exit are distinct. Shutdown must give
independent workers time to release their resources without serially spending
a full timeout on each worker or each dependency.

## Worker shutdown

The shutdown signal closes worker admission and requests stop on all
registered workers. During group shutdown, each worker gets one deadline for
its stop hooks and close, starting when the group begins to stop. Peers
receive stop independently. Stop hooks for an individual worker still run in
order: prepare state, interrupt work, and wake waiters.

A worker that waits for dependencies shares one absolute deadline
across dependency waits and its own exit. It does not invoke its finalization
hook before those dependencies finish. Expiry is reported separately from
exit; it cannot publish completion or release resources on behalf of work
that is still running.

A cancellation scope tracks a resource only while its blocking operation is
registered. If the scope was already cancelled and interrupting the resource
raises during registration, the operation does not start, the error propagates,
and the resource is removed from the scope.

## Finite subprocesses

Search, JSON queries, result filters, and worktree commands share process
group startup, cancellation registration, timeout cleanup, and reaping.
Search, queries, and filters request `SIGINT` on cancellation; worktree
commands and subprocess timeouts use `SIGKILL`. Each tool interprets the exit
status and decides how to publish output. Worktree commands keep the exact
merged stream, including bytes captured before a failure. JSON queries and
result filters append a labeled stderr section; workspace search keeps the
streams separate for parsing. Interactive PTYs and persistent protocol
servers have separate lifetimes.

## Background jobs

The caller supplies a fresh cancellation token for each job, using the token
that can interrupt the resource the job owns.
The registry requests cancellation but does not know how to stop a subprocess
or another work-specific resource. The `kill` result confirms the request,
not that the work exited.

Admission chooses whether the work owns and writes the reserved
terminal artifact or the registry writes the returned text. A job's tool
identifier does not determine how to store its output. Terminal artifacts
retain exact bytes; text publication retains the existing conflict recovery.

Admission owns the release callback even if it rejects the job or fails to
start its worker. It invokes the callback once, outside the registry lock,
and does not publish completion until the callback has run. A worker that
does not exit keeps its resources; stopping or waiting does not substitute
for the callback. See [agent directories](agent-directories.md) for leases and
[subagents](subagents.md) for assignment and attempt lifetimes.

## Foreground invocations

Shell commands and model requests use the same cancellation implementation,
with separate instances for separate lifetimes. A PTY registers its process
group for `SIGINT`; a provider registers its own interruptible resources.

Each foreground tool invocation has its own cancellation token. A
turn interruption also interrupts the active tool, but a tool deadline does
not cancel its containing turn. Expiry therefore cannot affect the next tool
invocation, and completing cleanup never clears a user's stop request.

## Model requests and compaction

Model requests require a cancellation token from their caller. A utility
request registers its own bounded request with that token, so stopping the
caller also stops the utility request without giving its deadline authority to
cancel the caller. Background compaction owns the token for its request;
installing its result uses the current turn's token because it changes that
turn's history. A turn that is already cancelled does not consume the pending
result; a later turn can still install it.

Each idle cache probe timer uses the token created when it was armed. A
callback from a disarmed timer cannot start a probe for a newer timer.

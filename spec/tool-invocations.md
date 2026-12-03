# Tool invocations

The offered tool definition ties argument handling to the catalog snapshot
used for the model request. The same snapshot identifies the tool and its
access restrictions during execution.

## Binding and admission

The catalog entry binds tool-specific arguments and enforces filter
and access restrictions before a scheduler can admit the operation. Tool
binders own constraints that depend on the operation's meaning; for example,
a filesystem batch can report individual operation failures and retain earlier
successes. A schema problem in one operation does not by itself reject a batch.

Binding `fs` creates a call with its parsed operations, captured directory,
read context, and instruction guard. The call refers to the session's
filesystem executor; it does not own a separate lock or set of operation keys.
The executor serializes batches and LSP rename applications. Both use the same
operation keys, proposal store, undo history, and post-edit diagnostics.

CWD, key, expectation, and result-filter fields have shared definitions.
Validation uses the offered expectation schema, including required limits
for `run`. Non-finite limits are rejected because they cannot bound a call.
The captured directory, filter, expectation, and background selection are
invocation metadata, not tool-specific arguments.

The scheduler retains control of budgets, deadlines, and leases. See
[agent working directories](agent-directories.md) for captured directories,
and [the shell interface](shell-interface.md) for model-facing diagnostics,
filtering, and artifact behavior.

Every invocation supplies a cancellation token. Tool entry points require it;
the foreground or background scheduler supplies it before execution. A
background tool job cancelled before it starts skips the operation. A lookup
that does not record effects, such as model listing, also skips execution if
already cancelled and discards a reply that arrives after cancellation.
Other tools retain their outcomes because they may report completed effects
or partial results. A deadline still reports a timeout rather than a user
interruption. Model listing registers its HTTP request with the token so
cancellation wakes a blocked read rather than merely discarding the reply.

## Outcomes

A structured outcome supplies model text from its details; callers
do not have to supply both the details and a JSON string representing them.
An explicit presentation or provider content override is independent of the
structured outcome. This keeps durable records, model text, and terminal
display distinct without treating serialized JSON as execution state.

For `fs`, the model receives a batch report. The terminal displays operation
bodies or compact summaries without repeating the batch heading. Both forms
use the same operation order; raw output remains in its artifact channel.

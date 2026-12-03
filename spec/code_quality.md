# Code quality

Clive's code should be easy to follow from caller to owner. A reader should
be able to see what an operation does, which object owns its rules, and where
a failure is handled without tracing a chain of forwarding methods.

## Perform the operation directly

Do not look before you leap (DNLBYL): if an operation already rejects an
invalid input, perform it directly. Do not check for the same failure and
raise a different error. Read required data with `record["id"]`, not a
membership check followed by a custom exception or a `.get()` that turns a
missing field into `None`. Open a required file directly rather than checking
whether it exists first.

Use a default only when absence has a defined meaning. In an LSP symbol tree,
omitted `children` means there are no children; a missing required position
field means the response cannot be used. Do not treat those cases alike.

Handle errors where there is something to do about them. A tool can report a
failed lookup with the context of the operation and return control to the
session. The lookup itself need not catch or rename the exception. If a
boundary must translate an exception to satisfy its contract, preserve the
original cause.

## Rely on the API contract

Use the values an API promises to return. Do not add checks for imagined
violations of its contract. For example, use an integer field as an integer
instead of checking whether the API returned a boolean. Handle variations
the API actually supports. Enforce Clive's own rules where Clive makes the
decision: for example, the edit applier rejects overlapping edits because
Clive does not apply them.

Avoid `isinstance()`, `issubclass()`, and equivalent checks whenever a better
object-oriented design is possible. Let an object enforce the rules for the
state it owns. Use a shared interface for shared behavior and separate
operations for distinct contracts. Being external does not by itself justify
revalidating a value. When Clive is responsible for validating an input, do it
once at the boundary that accepts it, not in its callers. Do not replace a
redundant type check with pattern matching or reflection.

## Keep representation with its owner

Pass domain objects internally. The consumer should ask the object for a
meaningful operation, not unpack its storage or recreate its representation.
For example, rename resolution passes a `DocumentPosition` through unchanged.
The request builder calls `position.to_lsp()` when sending it to the language
server. It does not call `position._asdict()` or copy a dictionary carried
through the traversal. The position owns the wire representation; the request
builder owns when to send it.

For [work with a lifetime](work-lifetimes.md), the context that starts the
work supplies its cancellation token. Once execution requires a token, lower
layers do not accept `None` or invent a fallback. A resource owner registers
the resource it can interrupt; callers do not reconstruct that logic.

## Remove complexity rather than moving it

A simpler design leaves fewer decisions for the reader to track. Delete
redundant checks, fallbacks, and intermediate representations. Moving an
unchanged validation routine into a class or helper does not simplify it.
A class earns its place by owning behavior, state, or an invariant that its
callers no longer have to manage. Adding a class is fine; adding indirection
without removing a responsibility from its callers is not.

When replacing an internal contract, migrate its callers, including test
callers, and remove the old path in the same change. Do not keep a shim or a
second calling convention for a use the application does not support.
Review the resulting call path as well as the diff. A smaller diff or a green
suite does not establish that a redundant path is gone; fewer lines are
useful evidence when they reflect fewer branches or representations, not
when the code is merely compressed. Preserve supported protocol forms,
recovery behavior, and the reporting of effects that already happened.

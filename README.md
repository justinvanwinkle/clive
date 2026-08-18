# Clive

Clive is a shell-like terminal interface for interacting with large language
models. It targets Linux, macOS, and Windows Subsystem for Linux. Native Windows
is not supported.

## Interpreter

Clive requires a free-threaded CPython 3.14 build and refuses to start on a
build with the GIL enabled. `.python-version` pins the interpreter, so `uv sync`
and `uv run` select it automatically. Because there is no GIL, treat shared
mutable state as genuinely concurrent: guard it with a lock or confine it to one
thread behind a queue, and never rely on an operation being atomic.

## Configuration

Clive loads user configuration from
`$XDG_CONFIG_HOME/clive/clive.toml`. If `XDG_CONFIG_HOME` is unset, empty, or
relative, the path is `~/.config/clive/clive.toml`. The file is optional and its
values recursively override `clive/default.toml`. Project configuration at
`./.clive/.clive.toml` is then merged over both layers.

Pass `--config PATH` to load a different user configuration file instead.

## Specification Contract

The `spec/` directory and the implementation must always describe the same
functionality:

- Every implemented behavior must have a specification that describes it.
- Every behavior in a specification must be implemented unless it is explicitly
  marked `PLANNED`.
- A functionality change must update its specification and implementation in the
  same change.

This one-to-one relationship is mandatory. Neither unspecified functionality nor
unimplemented, unmarked specifications may be merged.

## Code Rules

- Keep lines at or below 80 characters.
- Use absolute imports. Do not use relative imports.
- Named values live in `clive/constants.py`, not beside their first
  caller. A constant defined in the module that happens to use it first
  becomes an import from an unrelated subsystem the moment a second
  module needs it, and a duplicate the moment somebody declines to
  import it. Keeping them together also makes the whole tunable surface
  readable in one file. A value genuinely private to one module, such as
  a regular expression it alone applies, may stay local and underscored.
- Do not use dataclasses.
- Mutable state is owned, named, and passed. `main()` creates it and hands it
  to whatever needs it. This rules out module-level mutable values, `global`,
  `nonlocal`, singletons, class-level mutable attributes, memoizing decorators
  that outlive a call, and any other hidden place a value can be reached from
  without being passed there. Give the state a small class with named methods
  and pass the instance.

  The decisive reason is that global state fixes the number of instances at
  one. Whatever holds it can never be created twice in a process, so hosting
  two Clive sessions together stops being a design question and becomes a
  rewrite. Ownership costs nothing to establish now and cannot be retrofitted
  cheaply later.

  Two more follow. Hidden state makes a function untestable in isolation,
  because a test cannot construct the state it reads or reset what an earlier
  test left behind. It also makes a free-threaded build unsound: a
  module-level value is shared by every thread with no lock and no owner to
  add one.

  Constants are not state. A module-level value that is never rebound and
  never mutated, such as a style code, a timeout, or a frozen mapping, is
  fine.
- Omit type annotations unless ty cannot validate an important contract through
  inference. Run ty on unannotated code and fix every diagnostic; do not suppress
  ty rules without a concrete reason.
- Do not use Python async functionality. Use threads and thread-safe queues when
  concurrency is required.
- Core functionality uses the Python standard library. In particular, HTTP uses
  `urllib`; do not add `requests` or another HTTP dependency. The sole runtime
  dependency is `pygments`, for code syntax highlighting. Adding another needs
  an explicit decision; prefer pure-Python packages with no dependencies of
  their own.
- When implementing behavior already supported by a third-party terminal LLM
  client, inspect the OpenCode source at `~/checkout/opencode` before designing
  it independently. Its working provider integrations are the reference for
  undocumented external protocols.
- Never load configuration or derive configuration values at module import
  time. `main()` loads configuration once and passes it to the objects that use
  it.
- Every operation that can wait takes its timeout as a required argument. Do
  not give a timeout a default: the right limit depends on what the caller is
  waiting for, and a default silently makes that choice for callers who never
  stated one. A caller may pass a named constant, but it must pass something.
  Deferring to a timeout the object was already configured with is not a
  default and is allowed.

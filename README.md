# Clive

Clive is a shell-like terminal interface for interacting with large language
models. It targets Linux, macOS, and Windows Subsystem for Linux. Native Windows
is not supported.

## Install with uv

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed,
install Clive directly from GitHub:

```sh
uv tool install --python 3.15t git+https://github.com/justinvanwinkle/clive.git
clive
```

`3.15t` selects free-threaded Python 3.15. If your shell cannot find `clive`,
run `uv tool update-shell` and open a new terminal.

## Interpreter

Clive requires a free-threaded CPython 3.15 build and refuses to start on a
build with the GIL enabled. `.python-version` pins the `3.15t` series, so
`uv sync` and `uv run` select a matching build for the host platform.
Because there is no GIL, treat shared
mutable state as genuinely concurrent: guard it with a lock or confine it to one
thread behind a queue, and never rely on an operation being atomic.

## Run from a checkout

Run `./install.sh` to create `~/.local/bin/clive` as a symlink to this
checkout's `start.sh`. Add `~/.local/bin` to `PATH` if it is not already there,
then run `clive` from any directory. You can also run `./start.sh` directly
without installing the symlink. Both forms forward arguments to Clive and
preserve the directory from which you started it.

The launcher uses an existing uv that meets the `required-version` in
`pyproject.toml`. If uv is missing or too old, it downloads the official uv
installer with `curl` and installs a separate copy under
`~/.local/share/clive/bin`. It does not update a package-manager installation.
uv then installs the project's dependencies and pinned Python when needed.
The installer refuses to overwrite an unrelated `~/.local/bin/clive`.

## Configuration

Clive loads user configuration from
`$XDG_CONFIG_HOME/clive/clive.toml`. If `XDG_CONFIG_HOME` is unset, empty, or
relative, the path is `~/.config/clive/clive.toml`. The file is optional and its
values recursively override `clive/default.toml`. Project configuration at
`./.clive/.clive.toml` is then merged over both layers.

Pass `--config PATH` to load a different user configuration file instead.

`clive/default.toml` is the complete configuration reference and the source
of every configurable default. Override only the values you want to change;
Clive recursively merges the three layers and rejects unknown keys. For
example:

```toml
[tools]
shell_timeout_seconds = 300
max_shell_output_bytes = 500000

[anthropic.oauth]
refresh_margin_seconds = 120
```

Runtime tuning belongs in `default.toml`, not in Python module constants.
Protocol identifiers, wire markers, style aliases, filenames, and other fixed
implementation values live in `clive/constants.py`, so every subsystem imports
the same definition.

## Specification Contract

Keep `spec/` and implementation synchronized in the same change. Specify every
implemented behavior; mark specified but unimplemented behavior `PLANNED`.

## Tool Use

Use dedicated read and edit tools rather than shell scripts. Read whole relevant
files instead of repeated contiguous slices; use symbol search or grep for
discovery.

For file previews, use `head` or `tail` on an `fs` read instead of counting
lines first.

## Development Workflow

Major changes use a separate branch and worktree through `~/bin/ws`. Keep the
main checkout on its main branch and integrate completed work through a
fast-forward or merge. Resolve merge conflicts in another branch/worktree.
Minor bug fixes and small documentation or style corrections may be edited
directly on the main branch; they do not require a worktree. Never switch the
main checkout to another branch. An implementation request authorizes local
branch and worktree preparation without separate approval. Verify the base
first. Commits, integration, publication, history rewrites, and worktree
removal require authorization from the user or the requested outcome.

## Code Rules

See [Code quality](spec/code_quality.md) for error handling, encapsulation,
and how to simplify an existing code path.

- **The interactive app must not die from an error.** Report the error, recover
  to a usable prompt, and preserve the session whenever the process can still
  operate.
- Keep lines at or below 80 characters.
- Use absolute imports. Do not use relative imports.
- Class names use PascalCase without a leading underscore, even within one
  module. Express boundaries through module APIs and ownership.
- Do not write module docstrings or substitute top-of-file comment blocks.
  Document module purpose in `spec/`; place comments beside the code they
  explain.
- Fixed named implementation values belong in `clive/constants.py`; runtime
  settings belong in `default.toml`. Genuinely module-private values, such as a
  regex used only there, may remain local and underscored.
- Do not use dataclasses.
- **No global mutable state.** Mutable state is owned, named, and passed.
  `main()` constructs process-lifetime owners; each session has its own state
  owner, including input history. Use small classes with named methods and pass
  instances to consumers rather than importing another layer to reach state.
  Prohibited: module-level mutable values, `global`, `nonlocal`, singletons,
  class-level mutable attributes, memoizing decorators that outlive a call, and
  other hidden shared state. Immutable, never-rebound module constants are
  allowed. Guard state shared by threads with locks or confine it behind queues.
  Explicit ownership permits independent sessions and isolated tests.
- **Do not use `getattr`, `hasattr`, or `setattr` on types we own.** Define
  explicit methods or properties on classes and interfaces instead. `getattr` is
  permitted ONLY when absolutely necessary for types we do not own, such as
  third-party packages or standard library objects with varying interfaces.
- Omit type annotations unless ty cannot validate an important contract through
  inference. Run ty on unannotated code and fix every diagnostic; do not
  suppress ty rules without a concrete reason.
- Do not use Python async functionality. Use threads and thread-safe queues when
  concurrency is required.
- Core functionality uses the Python standard library. In particular, HTTP uses
  `urllib`; do not add `requests` or another HTTP dependency. The sole runtime
  dependency is `pygments`, for code syntax highlighting. WebSocket transport
  uses the standard library. Do not add runtime dependencies.
- When implementing behavior already supported by a third-party terminal LLM
  client, inspect the OpenCode source at `~/checkout/opencode` before designing
  it independently. Its working provider integrations are the reference for
  undocumented external protocols.
- Never load configuration or derive configuration values at module import
  time. `main()` loads configuration once and passes it to the objects that use
  it.
- Operations that can wait require an explicit timeout, passed per call or
  previously configured on the object; do not supply an implicit default.
  Terminal journal replay is exempt: it runs to completion because timing out
  the waiting thread neither cancels replay nor lets the terminal resume.

# Mode Servers

Status: PARTIALLY IMPLEMENTED

## Purpose

Clive delegates generic text behavior and file-specific diagnostics behind one
file-tool interface. The model does not select or communicate with modes
directly. Configurable mode discovery and external mode servers are `PLANNED`.

## Identification (`PLANNED`)

- A file identifier will identify a file type without knowing which mode
  servers are available.
- Known filename extensions will take precedence over shebangs.
- Files without a known extension may be identified from Python and JavaScript
  shebangs.
- An unknown UTF-8 file will be text, and an unknown file containing binary
  data will be binary.
- A missing file will be text so a plain-text mode can create it.

## Current Generic File Tool

- The base text mode implements batched reads, V4A patches, content-ledger
  behavior, and undo. The mode router coordinates it with the Python,
  TypeScript, Rust, and Go modes. The tool server exposes those operations
  through MCP and dispatches shell commands to the bounded shell executor.
- Shell commands are bounded. A command that exceeds
  `[tools].shell_timeout_seconds` (default 120) is killed and reports a
  `timeout` status with the output produced so far. Output longer than
  `[tools].max_shell_output_bytes` (default 200000) is truncated with a
  visible marker and the result reports `truncated`. Both bounds favor
  keeping the session responsive over output completeness.
- Every shell result tees its whole output to `{output-id}_output.log` in the
  session directory and reports that path as `output_path`, including when the
  command timed out. Truncation therefore bounds what the model reads without
  discarding anything: the model can read the file when it needs the rest.
- Each operation has a key that is unique across the whole session and
  receives an individual result. Keys recorded in persisted undo history
  stay reserved after a restart resumes the session.
- An operation that fails unexpectedly (for example a filesystem error)
  produces an error result for its key; the remaining operations in the
  batch still execute.
- Patch file sections apply independently, so one failed section does not
  discard successful sections.
- Successful patch and undo results contain standard unified diffs generated
  from the content before and after the applied mutation. Added and restored
  files diff from `/dev/null`, deleted files diff to `/dev/null`, and moves use
  the source and destination paths. Partial results include diffs only for
  sections that were applied.
- A move rejects an existing destination without changing either file. It
  writes a new destination before removing the source.
- Malformed tool argument envelopes return tool errors instead of terminating
  the session.
- The file tool accepts an explicit diagnostics operation. Python, TypeScript,
  JavaScript, Rust, and Go diagnostics are served by built-in modes;
  unsupported file types are reported, and diagnostics for a missing file
  report `missing`.
- A mode failure degrades instead of ending the session: when a mode cannot
  serve diagnostics after a mutation (for example its language server cannot
  start), the file changes stand and each mutating result carries a
  `diagnostics_error` explaining why diagnostics are unavailable.

## Shared Language-Server Behavior

- Built-in language modes start their configured server commands lazily and
  communicate using LSP over standard input and output.
- Supported file changes produce `didOpen`, versioned full-document
  `didChange`, and `didClose` notifications as appropriate. Each mode maps a
  filename extension to the language ID sent with `didOpen`.
- After a supported patch or undo, Clive requests fresh diagnostics and
  includes normalized diagnostics in the structured tool result sent to the
  model. Diagnostics can also be requested explicitly.
- Diagnostic paths use the shortest safe contextual form. A path inside the
  workspace is relative to the workspace root. Any other path inside the
  user's home directory starts with `~/`. Outside the home directory, a path
  in the workspace parent's subtree may use exactly one `../`; paths farther
  away remain absolute. Clive never emits a `../` path that traverses from the
  home directory into its parent.
- Clive answers requests a language server makes of it. It holds no
  language-server settings, so a `workspace/configuration` request is answered
  with one null entry per requested item, leaving the server on its own
  defaults. The entry count must match the request: ty treats a shorter array
  as fatal and exits.
- Language-server requests are bounded by the mode's configured
  `request_timeout_seconds` (default 60). A server that exceeds the bound is
  killed and the failure is reported through the mode-failure degradation
  above.
- A language server that crashes or stops responding does not end the
  session: the failure surfaces as a degraded result, Clive discards the dead
  server's document state, and the next supported operation starts a fresh
  server that re-opens files with `didOpen`.
- Clive shuts down the language server when the session closes. The shutdown
  handshake is bounded to 5 seconds; a server that ignores it is terminated.
- A mixed-language mutation notifies every matching mode even if one mode
  fails. The completed file changes stand and the result reports that
  diagnostics were unavailable.

## Python Mode

- The Python mode supports `.py` and `.pyi`, both with language ID `python`.
- It runs `[python].command` (default `ty server`) and requests pull
  diagnostics, using pushed diagnostics when the pull response has none.
- The Python mode runs Ruff (`ruff server`) as a second pull-diagnostic server
  by default. It may run any number of additional language servers configured
  with `[[python.servers]]`. Replacing `python.servers` with an empty array
  disables the default Ruff server. Each entry requires `name`, `command`, and
  `diagnostics_kind` (`pull` or `push`), and may set
  `request_timeout_seconds`; otherwise it inherits the Python mode timeout.
  Diagnostics from all servers are concatenated in configuration order. Every
  server is synchronized even when another fails, after which the mode reports
  the combined failures through normal mode-failure degradation.

## TypeScript Mode

- The TypeScript mode manages its own Bun runtime and npm packages under
  `$XDG_CACHE_HOME/clive/typescript`. If `XDG_CACHE_HOME` is unset, empty, or
  relative, it uses `~/.cache/clive/typescript`. It does not require Node, npm,
  or a globally installed language server and never changes the workspace's
  package files or `node_modules`.
- `[typescript].bun_version` selects the pinned Bun release (default 1.3.14).
  Clive downloads the matching Linux or macOS x64/ARM64 release on first use,
  verifies its release SHA-256 digest, and atomically publishes the executable
  into the cache. Unsupported versions and platforms fail explicitly.
- Clive installs pinned `typescript-language-server` 5.3.0 and TypeScript 5.9.3
  packages with lifecycle scripts disabled and a frozen Bun lockfile. A
  cross-process file lock serializes setup; completed environments are reused.
  Download, lock, and install waits share the bound configured by
  `[typescript].install_timeout_seconds` (default 120).
- When the workspace contains
  `node_modules/typescript/lib/tsserver.js`, Clive supplies that absolute path
  through both the server's initialization options and configuration, making
  the workspace's TypeScript version authoritative. Otherwise it supplies the
  managed TypeScript 5.9.3 installation.
- It supports `.ts`, `.mts`, and `.cts` with language ID `typescript`; `.tsx`
  with `typescriptreact`; `.js`, `.mjs`, and `.cjs` with `javascript`; and
  `.jsx` with `javascriptreact`.
- The TypeScript language server publishes diagnostics asynchronously. Clive
  clears the previous result after each open or change and waits up to
  `[typescript].request_timeout_seconds` for a fresh publication. It does not
  send the pull-diagnostics request that `typescript-language-server` does not
  implement.

## Rust Mode

- The Rust mode supports `.rs` with language ID `rust`.
- It manages rust-analyzer under `$XDG_CACHE_HOME/clive/rust`. If
  `XDG_CACHE_HOME` is unset, empty, or relative, it uses
  `~/.cache/clive/rust`. It does not change the workspace.
- `[rust].analyzer_version` selects the pinned rust-analyzer release (default
  2026-08-17.4). On first use, Clive downloads the matching Linux or macOS
  x64/ARM64 release, verifies its published SHA-256 digest, and atomically
  publishes the executable into the cache. Unsupported versions and platforms
  fail explicitly.
- A cross-process file lock serializes setup; completed installations are
  reused. Download and lock waits share the bound configured by
  `[rust].install_timeout_seconds` (default 120).
- In a Cargo project, Clive waits for rust-analyzer's pushed `cargo check`
  diagnostics. For a detached `.rs` file, Clive registers that file as a
  standalone linked project, waits for rust-analyzer to finish loading it,
  and requests pull diagnostics. Switching between detached files restarts
  rust-analyzer with the requested file as the standalone project.
- Diagnostic waits are bounded by `[rust].request_timeout_seconds`.
- Clive manages rust-analyzer, not the Rust compiler or Cargo. A workspace that
  requires them must provide its own Rust toolchain.

## Go Mode

- The Go mode supports `.go` with language ID `go` and uses pushed gopls
  diagnostics.
- It manages gopls under `$XDG_CACHE_HOME/clive/go`. If `XDG_CACHE_HOME` is
  unset, empty, or relative, it uses `~/.cache/clive/go`. It does not change
  the workspace.
- `[go].gopls_version` selects the pinned gopls release (default 0.23.0).
  Because the official project publishes source rather than binary release
  assets, Clive runs `go install golang.org/x/tools/gopls@v0.23.0` on first
  use and atomically publishes the resulting executable into the cache. A Go
  toolchain is therefore required when the selected gopls version is not yet
  cached.
- A cross-process file lock serializes setup; completed installations are
  reused. Build and lock waits share the bound configured by
  `[go].install_timeout_seconds` (default 300). The build reports progress
  every 5 seconds.
- Diagnostic waits are bounded by `[go].request_timeout_seconds` (default 60).

## Mode MCP Servers (`PLANNED`)

- A mode MCP server is a transport adapter around a file plugin.
- Built-in and future external mode servers expose equivalent MCP behavior.
- MCP message parsing, tool dispatch, and transport do not belong to plugins.

## Current Mode Contract

The mode router coordinates the base text mode with a minimal language-mode
contract, implemented today by the Python, TypeScript, Rust, and Go modes:

- `notify_changes(event)` receives the changed paths after a mutating batch
  and returns a mapping of resolved paths to normalized diagnostics.
- `diagnostics(path)` returns normalized diagnostics for a supported file or
  `None` for an unsupported one.
- A mode reports failures of its own machinery by raising `ModeError`;
  the server degrades as described above instead of ending the session.

## Plugin Contract (`PLANNED`)

- A file plugin will have a stable name and declare the file types it
  understands.
- Every file plugin will implement file reads, patches, undo, and change
  notifications.
- A language plugin will additionally implement symbol reads, definition
  lookup, reference lookup, diagnostics, and structural import insertion.
- The mode MCP server will translate MCP tool calls into these plugin
  operations and translate plugin results back into MCP content.

## Selection (`PLANNED`)

- A configured mode will be selected when it is registered and declares
  support for the identified file type.
- Invalid configured selections will fail instead of silently choosing another
  mode.
- Without configuration, the supporting mode with the lexically smallest name
  will be selected. Registration order will not affect the result.
- If no registered mode supports the file type, Clive will use the configured
  fallback mode.
- Duplicate mode names will be rejected.

## Undo

- Undo remains part of the file-plugin contract.
- Clive provides `UndoManager` as the standard implementation so language
  plugins do not reimplement persistence, eviction, reverse edits, or conflict
  detection.
- The session owns one undo manager with a default global budget of 10 MiB,
  configurable through `[undo].max_bytes`.
- Passing the same undo manager through all modes is `PLANNED`. Each mode will
  invoke it from its `undo` implementation, then synchronize its language
  servers for every resulting file change.
- History is stored in the session directory and remains available if the mode
  server is restarted during the session.
- Undo applies reverse edits rather than replacing an entire modified file.
  Unrelated concurrent edits outside the reversed areas are preserved.
- Undo fails before writing any file when an affected area no longer matches
  the state produced by the original edit. A failed undo remains available for
  a later retry.
- The oldest complete operations are evicted first. An individual operation
  larger than the history limit is not retained.

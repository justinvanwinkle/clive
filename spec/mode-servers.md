# Mode Servers

Status: PARTIALLY IMPLEMENTED

## Purpose

Clive will delegate file-specific behavior to mode MCP servers. The model uses
one file-tool interface and does not select or communicate with modes directly.
Mode routing and concrete language plugins are `PLANNED`.

## Identification

- `FileIdentifier` identifies a file type without knowing which mode servers
  are available.
- Known filename extensions take precedence over shebangs.
- Files without a known extension may be identified from Python and JavaScript
  shebangs.
- An unknown UTF-8 file is text, and an unknown file containing binary data is
  binary.
- A missing file is text so a plain-text mode can create it.

## Current Generic File Tool

- The built-in generic file tool implements batched reads, V4A patches, and
  undo while mode routing remains planned. It also executes shell commands
  through `zsh` in the workspace root.
- Each operation has a key that is unique across the whole session and
  receives an individual result. Keys recorded in persisted undo history
  stay reserved after a restart resumes the session.
- An operation that fails unexpectedly (for example a filesystem error)
  produces an error result for its key; the remaining operations in the
  batch still execute.
- Patch file sections apply independently, so one failed section does not
  discard successful sections.
- A move rejects an existing destination without changing either file. It
  writes a new destination before removing the source.
- Malformed tool argument envelopes return tool errors instead of terminating
  the session.
- The file tool accepts an explicit diagnostics operation. Python diagnostics
  are served by the built-in Python mode; unsupported file types are reported,
  and diagnostics for a missing file report `missing`.
- A mode failure degrades instead of ending the session: when a mode cannot
  serve diagnostics after a mutation (for example its language server cannot
  start), the file changes stand and each mutating result carries a
  `diagnostics_error` explaining why diagnostics are unavailable.

## Python Mode

- The built-in Python mode starts the configured `ty server` command lazily and
  communicates with it using LSP over standard input and output.
- Changes to `.py` and `.pyi` files produce `didOpen`, versioned full-document
  `didChange`, and `didClose` notifications as appropriate.
- After a Python patch or undo, Clive requests fresh pull diagnostics and
  includes normalized diagnostics in the structured tool result sent to the
  model. Diagnostics can also be requested explicitly for a Python file.
- Clive shuts down the language server when the session closes.

## Mode MCP Servers (`PLANNED`)

- A mode MCP server is a transport adapter around a file plugin.
- Built-in and future external mode servers expose equivalent MCP behavior.
- MCP message parsing, tool dispatch, and transport do not belong to plugins.

## Plugin Contract

- The `FilePlugin` and `LanguagePlugin` Python protocols are implemented.
- Concrete plain-text and language plugins are `PLANNED`.
- A file plugin has a stable name and declares the file types it understands.
- Every file plugin implements file reads, patches, undo, and change
  notifications.
- A language plugin additionally implements symbol reads, definition lookup,
  reference lookup, diagnostics, and structural import insertion.
- The mode MCP server translates MCP tool calls into these plugin operations and
  translates plugin results back into MCP content.

## Selection

- `FileIdentifier` and `ModeRegistry` are implemented, but application routing
  through the registry is `PLANNED`.
- A configured mode is selected when it is registered and declares support for
  the identified file type.
- Invalid configured selections fail instead of silently choosing another mode.
- Without configuration, the supporting mode with the lexically smallest name
  is selected. Registration order does not affect the result.
- If no registered mode supports the file type, Clive uses the configured
  fallback mode.
- Duplicate mode names are rejected.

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

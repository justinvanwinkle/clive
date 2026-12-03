# Mode Servers

Status: PARTIALLY IMPLEMENTED

## Purpose

Clive delegates generic text behavior and file-specific diagnostics behind one
file-tool interface and exposes language intelligence through a stable generic
LSP MCP catalog. The model selects operations and file paths, not language
modes. Configurable mode discovery and external mode servers are `PLANNED`.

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

- Every tool accepts a per-call `cwd`. Tools document whether they use or
  ignore it. Directory-sensitive calls resolve relative paths against their
  captured directory without changing process-wide directory state.
  Shell commands, filesystem operations, searches, JSON queries, and file-copy
  clipboard operations use this directory. Directory-independent tools remove
  it before dispatch and omit it from human invocation text. Remote tools that
  declare their own native `cwd` retain that argument.
- Filesystem calls use an immutable directory view. Undo records, operation
  keys, artifacts, and read-baseline ownership remain shared with the original
  filesystem owner. Instruction discovery and post-edit diagnostics use the
  same captured directory as execution. Search and result-filter subprocesses
  also receive the call directory explicitly.
- The base text mode implements batched reads, V4A patches, content-ledger
  behavior, and undo. The workspace registry supplies a mode router for the
  captured directory. That router coordinates diagnostics and change
  notifications with the Python, TypeScript, Rust, and Go modes. The tool
  server exposes those operations
  through MCP and dispatches shell commands to the bounded shell executor.
- Shell commands are bounded. A command that exceeds
  `[tools].shell_timeout_seconds` (default 120) is killed and reports a
  `timeout` status with the output produced so far. Output longer than
  `[tools].max_shell_output_bytes` (default 500000) is truncated with a
  visible marker and the result reports `truncated`. Both bounds favor
  keeping the session responsive over output completeness.
- Shell commands inherit Clive's complete process environment, including the
  user's `PATH`. This applies to direct argument-list commands and commands
  that explicitly invoke `zsh -c`. Clive overrides environment-selected pager
  variables with noninteractive settings, including `PAGER=cat` and
  `GIT_PAGER=cat`, so a child cannot wait on an interactive pager.
- Every shell result tees its whole output to `{output-id}_output.log` in the
  session directory and reports that path as `output_path`, including when the
  command timed out. Truncation therefore bounds what the model reads without
  discarding anything: the model can read the file when it needs the rest.
- The `read_command_output` tool reads a shell output artifact by the alias in
  the corresponding `run` call's `key`. Reusing an alias makes the most
  recently started invocation authoritative immediately, regardless of its
  eventual status. A start failure therefore replaces the prior alias target
  with the new invocation's empty output artifact. Alias mappings persist for
  the session and remain available after resuming it.
- Every model-requested shell result reports integer `elapsed_ms` wall-clock
  time measured with a monotonic clock, including validation errors, process
  start failures, nonzero exits, timeouts, and interruptions.
- Each filesystem batch operation has a key that is unique across the whole
  session and receives an individual result. Keys recorded in persisted undo
  history stay reserved after a restart resumes the session. A `run` call's
  key is instead a reusable command-output alias.
- The built-in file tool sends every result to the model as Markdown. A batch
  has an `fs` heading, its execution mode, and one operation heading per key
  and non-`ok` status. Successful `ok` status is omitted because the returned
  operation content already implies success. Scalar metadata uses concise
  Markdown lists. Content and diffs use literal fenced blocks. Diagnostics use
  one
  `path:line:column: severity[code]: message` line each, omit absent codes and
  empty fields, and include related information only as indented `note:` lines.
  Other nested metadata is summarized rather than recursively expanded.
  Structured result data remains separate in the tool protocol and is not
  embedded in the model-facing text.
- An exact full-file read derives its baseline from the requesting AI's
  retained conversation history. It returns complete content without a usable
  baseline, `unchanged` when the file still matches, and a unified diff when
  a usable baseline exists and the file has changed. No file-tool execution
  ledger is authoritative: rebuilding from the same retained history produces
  the same baseline and read result.
  Read metadata is stored on the journal row containing the delivered result,
  outside the provider item. It records the path, view, exact content, byte
  digest, and any prior baseline dependency. Metadata is committed only with
  the result actually recorded after filtering and expectation handling.
  A retained diff is usable only when its baseline chain is also retained.
  Compaction and retention summaries remove the corresponding eligibility;
  retained full-read rows preserve it. Old histories without read metadata
  conservatively require another complete read.
  Different AIs never share read baselines merely because they share tools.
  Unrecorded, rejected, filtered, background-only, and partial reads do not
  establish a source-file baseline. A successful full read in a partly failed
  batch still qualifies if its complete result is recorded. Patch and undo
  execution do not establish a baseline by themselves.
  Command-output reads keep separate ledger entries for plain and raw model
  views, so changing `strip_ansi_colors` returns the requested representation.
  Their unchanged check compares original bytes, not just rendered text.
- A read inside the session's command-output directory interprets terminal
  controls independently for each file before formatting model-facing Markdown.
  Line ranges and numbering select the final rendered lines. With
  `strip_ansi_colors=false`, LF-delimited source lines retain their controls,
  including carriage returns. Plain text without controls keeps its newlines.
- Such reads snapshot the original bytes for display and replay. Display uses
  raw artifact references rather than embedding command bytes in XML. A ranged
  read limits only the model's view; replay uses the complete byte snapshot
  because isolated final lines cannot reproduce earlier cursor operations.
  Mixed batches retain their operation order and ordinary Markdown results.
  An internal envelope separates model Markdown from display references;
  expectation limits and result filters operate on the model Markdown, not
  that envelope. Background result files also store the model Markdown.
  The envelope is not sent to the provider.
- A read path may instead name a glob. Directory paths are rejected so an
  accidental broad read cannot recursively load the workspace. The `glob`
  operation lists directory contents without reading them. Reads may select an
  inclusive `start_line` and `end_line`, and may prefix selected lines with
  line numbers. Alternatively, `head=N` selects the first N lines and `tail=N`
  selects the last N lines without a separate line-count request. Each option
  applies independently to every matched file. A shorter file returns all its
  lines; an empty file returns no lines. Line numbering retains the original
  1-based line indices. Terminal summaries report the actual selected range.
  Head and tail use the same terminal-line rendering and complete raw snapshots
  as other selections. They never establish a full-file read baseline, even
  when the selection covers the whole file.
  Successful selection reads return literal Markdown and write
  the same Markdown to one artifact under the session directory. Each text
  file has an external path and line-range heading followed by a fenced block
  whose opening fence names the detected file language. Binary files are
  skipped. Normal tool-result size rules determine whether a retention
  decision is required.
- The router forwards read selection options unchanged. The base text read
  boundary validates them once before entering its private selection path:
  line bounds are positive integers, excluding booleans; the end cannot precede
  the start; line numbering is a boolean. Head and tail counts are positive
  integers, excluding booleans. Head and tail are mutually exclusive and cannot
  combine with `start_line` or `end_line`. Invalid selections write no read
  artifact and do not update the content ledger.
- Reads are bounded by `[tools].max_read_bytes` (default 200000). An exact
  read of a larger file, and a selection read whose accumulated text passes
  the bound, both report `too_large` with the byte count instead of content.
  The selection bound also applies to head and tail reads.
- Every built-in tool description includes concrete argument examples for its
  significant modes. File-tool examples cover exact and ranged glob reads,
  directory listings, patch, undo, and diagnostics. Other descriptions cover
  direct and shell commands, JSON queries, regular-expression and
  path-restricted searches,
  recursive globs, Git path filtering, bounded screen reads, and TTY reports.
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

- The capability matrix is hardcoded for the supported language servers.
  Clive publishes it before the first model request without probing servers,
  starting processes, or installing managed tooling. Language servers and
  managed-tool installation remain lazy: only an actual operation starts the
  corresponding server. Startup never derives the catalog from an initialize
  reply or from the file types currently open.
- MCP language tools use generic `lsp_...` names, arguments, and descriptions.
  Each description states the operation's meaning, returned result, supported
  file extensions, and an example. Capability-dependent tools are registered
  from the fixed server profiles. Names, schemas,
  descriptions, and ordering are frozen for the session; opening a new file
  type does not add or remove tools or rewrite their descriptions.
- Calls route by file extension and the advertised server capability. An
  operation on a file type excluded from its description is an argument error,
  not an advertised but unimplemented capability. Server crashes and timeouts
  are operational errors. A server that does not honor its declared capability
  contract reports an operational/configuration error without changing the
  catalog.
- LSP formatting and refactoring operations return proposed LSP edits, not
  filesystem mutations. Clive retains supported edits as proposals with an ID,
  source-server identity, encoding, file-content snapshots, and a readable diff.
  Alternative code actions remain separate proposals. Callers apply a chosen
  proposal through `fs` with `op: "apply_lsp_edit"` and its `proposal_id`; they
  do not translate LSP ranges into patches. Server-initiated
  `workspace/applyEdit` is explicitly rejected; returned code-action commands
  are not executed.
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
- Clive immediately kills the language server's process group when the session
  closes. Session exit does not perform the request-timeout-bounded LSP
  shutdown handshake because no language-server work remains to preserve.
- A mixed-language mutation notifies every matching mode even if one mode
  fails. The completed file changes stand and the result reports that
  diagnostics were unavailable.

## Generic LSP Tool Surface

The fixed profiles cover Python (`.py`, `.pyi`), TypeScript/JavaScript (`.ts`,
`.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`), Rust (`.rs`), and Go
(`.go`). Each tool description contains its complete supported extension list.
The operation names below have the `lsp_` prefix:

- All four language groups: `diagnostics`, `goto_definition`,
  `goto_type_definition`, `goto_implementation`, `find_references`, `hover`,
  `document_symbols`, `workspace_symbols`, `completion`, `signature_help`,
  `prepare_rename`, `rename`, `code_actions`, `resolve_code_action`,
  `formatting`, `document_highlights`, `folding_ranges`, `selection_ranges`,
  `inlay_hints`, `semantic_tokens`, `semantic_tokens_range`,
  `prepare_call_hierarchy`, `incoming_calls`, and `outgoing_calls`.
- Python and Rust: `goto_declaration`.
- Python and TypeScript/JavaScript: `range_formatting`.
- TypeScript/JavaScript and Rust: `resolve_completion`, `resolve_code_lens`.
- TypeScript/JavaScript, Rust, and Go: `code_lenses`.
- Python and Go: `prepare_type_hierarchy`, `supertypes`, and `subtypes`.
- Python: `workspace_diagnostics`.
- Rust: `resolve_inlay_hint`, `on_type_formatting`, `semantic_tokens_delta`.
- Go: `document_links`.

Python uses ty for navigation and semantic queries and Ruff for formatting and
code-action resolution. Additional configured Python servers without a known
profile contribute diagnostics only; Clive does not guess their capabilities.
Replacing a configured command requires compatibility with its fixed profile.

Input paths select the language and must exist. Lines and characters are
1-based Unicode code-point positions; range ends are exclusive. Clive converts
them to LSP's negotiated position encoding. Results preserve native LSP values,
including URIs and zero-based ranges, grouped with source-server identity and
position encoding. Semantic token results include the token legend.
Resolve, hierarchy, and incremental-result queries require the source server
and the complete returned item or result ID; opaque state is not sent to a
different server. Missing results remain empty/null results, not fabricated
locations. Invalid arguments fail before dispatch. Formatting options specify
tab size and spaces explicitly. LSP queries do not apply returned edits or
execute returned commands; applying a retained proposal is a separate `fs`
operation.

A file query pins the source content used to encode positions. The
language-server owner synchronizes that same content before sending the request
and refuses to proceed if it detects a source change. A symbol rename uses the
same content for symbol resolution, prepare, and rename, so a position obtained
from one document cannot be sent against another.

UI lifecycle notifications and server-specific extensions remain internal or
unexposed. `workspace/executeCommand` is not offered because its arbitrary
side effects are outside this proposal-only interface. Generic metadata also
defines document-color, moniker, linked-editing, document-link resolution, and
workspace-symbol resolution operations for future supported profiles; no tool
is advertised unless its hardcoded profile declares it.

## Applying LSP Edit Proposals

- Proposal artifacts live under the session's `lsp_edits` directory and remain
  usable after resuming that session, subject to the same content preconditions.
  Proposal creation writes no target files. Native LSP results remain available
  so opaque resolve data is not lost.
- Clive translates `TextEdit` arrays and text-only `WorkspaceEdit` documents
  internally, respecting the source server's position encoding. Every range is
  interpreted against its original document, not against intermediate edits.
  Unsupported resource operations and unsafe/overlapping edits are rejected,
  not partially interpreted. Non-null LSP document versions require a matching
  captured document version.
- Known open documents use the content supplied to the language server.
  Unopened, unversioned targets are snapshotted when the proposal is captured;
  Clive cannot independently reconstruct an LSP server's earlier view of a
  closed file. Capture rejects known-document content that has already changed.
- `fs` claims all affected output artifacts and validates all target contents
  against the retained snapshots before any writes. It passes the exact
  before/after contents to the same file-update writer used by text patches.
  Text patches claim artifacts per section so an unavailable artifact does
  not block unrelated sections.
  The ordinary operation key, diff, content ledger, bounded undo history, and
  post-edit diagnostics apply. `fs undo` names the application operation key,
  not the proposal ID. Read-only subagents cannot apply proposals.
- Applied or partially applied proposals are consumed and cannot be replayed.
  Failed validation leaves files untouched. Ordinary patch I/O-failure behavior
  still applies; this is not a cross-file filesystem transaction and cannot
  prevent an unrelated external editor racing after the content preflight.
- Filesystem batches and intent edits share one admission and
  application boundary. An intent does not reserve its operation key during
  language-server discovery. Before mutation, the file owner checks and reserves
  that key under the same lock as batch application and undo.

## Intent-Based LSP Edits

`lsp_rename_symbol` is implemented; the remaining tools in this section
are `PLANNED`.

A verb layer will let the model request common server-computed edits by
intent, without positions, opaque resolve payloads, or proposal-ID
shuttling. Each intent tool runs the whole LSP chain in one call —
resolve the target, request, resolve the chosen item, capture, apply —
and applies an edit only when the intent selects exactly one. The raw
query tools remain unchanged; the raw edit-returning tools remain
available for cases the intent layer does not cover. Each intent tool
description states its refusal policy and one concrete example call.

### Symbol Resolution

- A `symbol` argument is one or more identifier segments joined by `.`
  (for example `close` or `LspMode.close`). Segments match symbol names
  exactly and case-sensitively.
- The resolver requests `textDocument/documentSymbol` from the endpoint
  serving the operation and computes one qualified name per symbol: the
  `name` chain from the document root to the node, joined by `.`.
  Hierarchical `DocumentSymbol` results derive the chain from
  containment; flat `SymbolInformation` results use `containerName`
  when present. Both shapes must be handled.
- The argument matches a symbol when its segments equal a suffix of the
  qualified name's segments. Exactly one match resolves. Several
  matches report `ambiguous` with every matching qualified name. Zero
  matches report `no_match` with the qualified names whose final
  segment equals the argument's final segment, which distinguishes a
  wrong container from a wrong name.
- The resolved position is the symbol's `selectionRange.start` for
  hierarchical results and `location.range.start` for flat results.
  The symbol's full range supplies range-scoped operations.

### Result Contract

- Every intent tool reports one `status`: `applied`, `ambiguous`,
  `no_match`, or `error`.
- An `applied` result carries the source server, the edited file list,
  the unified diff, post-edit diagnostics, the consumed `proposal_id`,
  and the operation key that `fs undo` names.
- `ambiguous` and `no_match` results apply nothing and carry
  candidates: qualified symbol names for symbol resolution, or
  title/kind pairs for code actions. Candidates never include opaque
  LSP payloads; a follow-up call selects by name or title.
- Selecting an action by title re-requests the action list. If the
  document changed and the title no longer matches uniquely, the call
  reports `ambiguous` or `no_match` instead of applying against stale
  content.
- Refusals that apply nothing: several matching code actions; disabled
  actions; actions carrying only a `command` and no edit
  (`workspace/executeCommand` remains unoffered); capture-reported
  proposal errors; several capable servers without an explicit
  `server` argument. The tools never apply a best guess.

### Tools

- `lsp_rename_symbol` (`path`, `symbol`, `new_name`, optional
  `server`) is implemented: resolve the symbol; when the server declares
  prepare support, gate through `textDocument/prepareRename` at the
  resolved position, reporting `no_match` on a null or refusing reply;
  then `textDocument/rename` and apply.
- `lsp_organize_imports` (`path`, optional `server`): request
  `textDocument/codeAction` over the whole document with
  `context.only = ["source.organizeImports"]`. Zero matching actions
  report `no_match`; several report `ambiguous`.
- `lsp_format` (`path`, `tab_size`, `insert_spaces`, optional `symbol`
  or explicit range, optional `server`): whole-document
  `textDocument/formatting`, or `textDocument/rangeFormatting` over
  the symbol's full range or the explicit range. Scoping arguments are
  accepted only for servers declaring range formatting.
- `lsp_fix` (`path`, optional 1-based `line`, optional `message`
  substring, optional `server`): request the server's diagnostics for
  the file, filter by line and/or case-sensitive message substring,
  then request `textDocument/codeAction` with
  `context.only = ["quickfix"]` and `context.diagnostics` set to the
  matching raw diagnostics over their combined range. One matching
  action applies; zero report `no_match` with the filtered
  diagnostics; several report `ambiguous` with titles.
- `lsp_code_action` (`path`, `symbol` or explicit range, optional
  hierarchical `kind` prefix, optional exact `title`, optional
  `server`): request actions over the range, filter by kind prefix and
  title, resolve the unique survivor through `codeAction/resolve` when
  the server declares resolve support, and apply.

### Chaining, Servers, and Application

- Every sub-request in a chain goes to one endpoint. Capability
  filtering usually selects it alone (Python rename is ty-only, Python
  formatting is Ruff-only). When several endpoints serve the operation
  for the file type, the call requires `server` and refuses otherwise.
  Resolve requests go to the server that produced the item; opaque
  item state never crosses the model boundary.
- Each sub-request is bounded by the mode's `request_timeout_seconds`;
  the chain is not atomic. Each request checks the pinned source content.
  Proposal capture and application also check their retained file snapshots.
- The tool server builds `lsp_rename_symbol` from the same endpoints as
  the query tools and supplies an applier bound to its proposal store
  and file-edit path. The applier admits the operation and commits the
  proposal through the filesystem batch edit path. The ordinary diff,
  content ledger, bounded undo history, and diagnostics apply.
  Operation keys share the session-unique `fs` key space, and `fs undo`
  names the intent call's key. Read-only subagents receive no intent
  edit tools.
- `lsp_fix` requires each mode to retain the server's raw LSP
  diagnostic items alongside the normalized diagnostics it already
  produces, keyed by document, so `context.diagnostics` carries the
  objects the server published for the synchronized document version.
  Raw items stay internal; model-facing diagnostics stay normalized.

## Shared Managed Installation

- Installation progress is diagnostic output on stderr, so a lazy install
  requested by an LSP tool cannot corrupt one-shot JSON output on stdout.
- Managed Go, Rust, TypeScript, ripgrep, and jaq environments share the same
  installation lifecycle. A complete cached installation bypasses the lock;
  otherwise setup acquires the existing tool-specific cross-process lock and
  rechecks readiness before installing. Lock and installation work use one
  configured deadline, and the lock is released on failure for later retries.
- Tool-specific readiness, platform validation, progress messages, archive
  validation, and atomic publication remain with the tool. Go requires both
  its private compiler and gopls, built in one staging directory and published
  together. TypeScript may reuse Bun while rebuilding missing packages.
  Constructing an environment does not install or validate unavailable
  releases.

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
  `[go].go_version` selects the pinned Go toolchain (default 1.26.6). On first
  use, Clive downloads the official Linux or macOS x64/ARM64 Go archive,
  verifies its published SHA-256 digest, and atomically publishes it into the
  cache. It uses that private toolchain to run `go install
  golang.org/x/tools/gopls@v0.23.0` and supplies the toolchain to gopls at
  runtime. Go mode therefore requires no system Go installation.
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

- `notify_changes(event, *, cancel)` receives the changed paths after a
  mutating batch and returns a mapping of resolved paths to normalized
  diagnostics. The filesystem tool passes the turn's cancellation, so an
  interrupt ends a pending language-server synchronization immediately
  instead of waiting for the request timeout. The edits are already applied;
  the interrupted synchronization is reported as a diagnostics error.
- `diagnostics(path, *, cancel)` returns normalized diagnostics for a supported
  file or `None` for an unsupported one.
- `pre_install()` installs managed executables and packages without starting a
  language server. Modes with externally configured commands perform no work.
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
- If the file still matches the recorded post-edit text, undo restores the
  recorded original text exactly. Otherwise undo applies reverse edits to
  preserve unrelated changes outside the reversed areas.
- Undo fails before writing any file when an affected area no longer matches
  the state produced by the original edit. A failed undo remains available for
  a later retry.
- If a filesystem write fails after earlier reversals succeeded, undo reports
  the completed changes and retains only the unfinished records. A retry,
  including after reopening the history, does not touch completed files.
- The oldest complete operations are evicted first. An individual operation
  larger than the history limit is not retained.

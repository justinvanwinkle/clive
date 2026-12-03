# Code cleanup before release

Baseline: `c6301fd`. Locations below refer to that revision. This tracker
covers stale interfaces, unfinished migrations, and the earlier factoring
review. It does not track the separate bug and packaging audit.

Start with the narrow removals, then finish one subsystem migration at a time.
Check off an item when application and test callers use the same contract, the
old path is gone, and the relevant behavior checks pass. Preserve assertions
when moving tests. Record the completing commit beside the item.

## Narrow removals

- [x] Remove `McpOAuth.authorization()`. The refresh-margin test now reads the
  header from `credentials()`. Completed in `c6301fd`. Operation ownership in
  OAuth is a separate open item below.
- [x] Return `TerminalSubmission` unconditionally from the interactive editor
  (`clive/terminal/input.py:1354`). Remove the return-form flag at its callers.
  Migrate `tests/terminal/test_output.py:32`; keep plain non-TTY input separate.
- [x] Remove the alternate outer `modes_for` argument in
  `clive/tools/server.py:1330`. Migrate `tests/tool_server.py:110` to the
  workspace registry. Keep the internal callback for edits and diagnostics.
- [x] Require session directory, provider, history, and lease in same-session
  `_restart_process()` (`clive/app.py:2052`). Update `tests/test_app.py:1347`;
  exercise new-session startup through the separate operation at `app.py:843`.
- [x] Retire `JsonQueryExecutor.execute_value()` and its test-only rejection
  and deletion of artifacts. The supported file API retains the complete
  artifact as documented in `spec/shell-interface.md`.

## Workspace tools and MCP

- [x] Resolve LSP execution through the workspace registry for every invocation
  (`clive/tools/lsp.py:199`). Migrate static-endpoint fixtures in
  `tests/tools/test_lsp_tools.py` and `tests/tools/test_lsp_rename_symbol.py`.
  Freeze advertised capabilities, not the startup server instance. Verify a
  change of invocation root per `spec/modes/workspace-directories.md`.
- [x] Require proposal capture for edit-capable LSP tools
      (`clive/tools/lsp.py:378`) and the collaborators for rename
      (`clive/tools/lsp_rename.py:21`). Remove the uncaptured edit-result path;
      retain native requests for symbol lookup and rename preparation. Check
      both capture and non-edit requests.
- [x] Require a connection generation when publishing an MCP cache refresh
  (`clive/tools/mcp_cache.py:57`). Remove generation-free publication and the
  cache's second freshness decision. Let `clive/tools/mcp_service.py:144` decide
  when to refresh. Migrate `tests/tools/test_mcp_cache.py`; preserve fresh-cache
  and offline behavior and rejection of stale publications.
- [x] Require an operation throughout network-capable MCP OAuth calls, from
      `credentials()` and `authenticate()` to HTTP (`clive/tools/mcp.py:282`,
      `clive/tools/mcp.py:1882`). Remove operation-free HTTP. Pass an operation
      in `tests/test_mcp_oauth_config.py`; retain refresh, browser login, and
      cancellation.

## Session and child ownership

- [x] Require the process `Shutdown` in `run_session` and `_run_session_loop`.
  Remove substitute construction and cleanup at `clive/session/loop.py:781`,
  `:843`, and `:1097`. Have direct session fixtures own shutdown explicitly.
- [x] Require the session's `InputHistory` (`clive/session/loop.py:784`). Give
  direct fixtures their own history; retain restored history on resume.
- [x] Normalize output and custom commands once in `run_session`. Remove the
  private loop's duplicate stdout and empty-command defaults at
  `clive/session/loop.py:1099`. Check plain output and custom command handling.
- [x] Require an owner for `AiSession` (`clive/session/loop.py:428`). Remove the
  unregistered construction path; migrate tests that construct sessions without
  owners, including `tests/providers/test_chat_completion.py:119`.
- [x] Pass the forked `DirectoryState` to every child. Remove the scalar working
  directory, process-cwd fallback, and conditional keyword forwarding at
  `clive/session/loop.py:1178`, `:2645`, and `clive/session/subagents.py:887`.
  Verify child inheritance and isolation; keep top-level directory restoration.
- [x] Require the assignment's round budget in `_run_agent`
  (`clive/session/loop.py:2623`). Update direct child-runner tests. Verify that
  interruption and continuation share the budget. Keep initial budget creation
  for top-level turns (`spec/subagents.md`).

## Interactive terminal setup

- [x] Make the session own raw input, renderer, history, and completion across
  prompts. Remove per-prompt creation, startup, and cleanup in `read_input()`
  (`clive/terminal/input.py:161`) and duplicate editor defaults at `:852` and
  `:885`. Migrate direct editor fixtures; keep the non-TTY session path.
- [x] Give the interactive renderer the session screen. Remove private-screen
  fallback (`clive/terminal/input.py:222`) and the prebuilt-renderer alternative
  to the output stream (`clive/session/loop.py:911`). Update the PTY fixture in
  `tests/terminal/test_input.py:1291`; exercise journal, screen, and waiting
  configuration through the same construction path as the CLI.
- [x] Require interactive completion settings and the activity frame interval
  (`clive/session/loop.py:873`, `:949`). Remove skipped completion discovery and
  the input-poll-interval substitute. Verify session discovery per
  `spec/completion.md` and keep animation timing independently configurable.

## Providers and application setup

- [x] Require fork, context-window, and effort callbacks for bound `LLMClient`
      instances and capability callbacks for `Provider`
      (`clive/providers/client.py:63`, `:230`). Remove partial-client fallbacks,
      especially reuse of the turn client for compaction at `:154`. Migrate
      direct client tests and verify compaction gets an independent client.
- [x] Require configured transport options in provider construction. Remove the
      implicit HTTP and independent compression defaults in
      `clive/providers/openai.py:76` and `clive/providers/http.py:288`. Migrate
      `tests/providers/test_openai.py:121`. Keep explicitly configured HTTP and
      the `auto` default from `clive/default.toml`.
- [x] Require the provider, model, cache key, recorder, and owner arguments that
      application callers already pass to `_create_model_client`
      (`clive/app.py:1698`). Migrate `tests/test_subagent_wire.py` and
      `tests/test_subagent_resources.py`. Keep the system-prompt fallback:
      application callers use it.
- [x] Give Codex credential refresh one synchronization owner per credential
      store. Trace session factories and subscription MCP (`clive/app.py:969`,
      `:1329`, `:1446`, `:1930`); each currently constructs its own `CodexAuth`
      lock. Verify independent clients using the same store coordinate refresh.
- [x] Obtain auth directly for standalone quota checks (`clive/app.py:1620`).
  Remove construction of a transport-owning client solely to read its auth.
- [x] Validate the common clean-call response format once. Trace
  `clive/call.py:246`, `clive/providers/client.py:206`, and provider validation.
  Retain startup preflight and provider-specific format restrictions.
- [x] Centralize catalog alias and Codex tier normalization in `ModelCatalog`
      (`clive/app.py:668`). Remove duplicate normalization in `_create_provider`
      at `:1736`, `:1763`, and `:1793`. Verify aliases, tiered models, and
      configured catalogs in clean calls and interactive sessions.

## Other factoring work from the structural review

- [x] Separate filesystem session execution from parsed call arguments
      (`clive/tools/server.py:854`). Keep one owner for keys, locking, edits,
      and undo. Remove tool cloning, lock reassignment, and the synthetic batch
      used by `apply_lsp_proposal()` at `:1238`. Exercise both filesystem and
      rename paths.
- [x] Render filesystem operation bodies directly (`clive/tools/server.py:973`,
  `:1016`). Remove one-item batches and heading slicing. Preserve the batch
  report for the model and operation summaries for the terminal.
- [x] Prepare each tool call once (`clive/session/multicall.py:61`,
  `clive/session/loop.py:2412`). Replace the three call-ID maps with ordered
  records for journaling and dispatch. Preserve exact transcript, safe replay,
  wrapper audit, and the distinction between rejected and malformed arguments.
- [x] Move model-switch effects into the `/model` operation
      (`clive/session/loop.py:1525`, `:2214`). Remove model snapshots around
      unrelated commands. Rebuild the prefix and persist the registry only for a
      real switch.
- [x] Accumulate streamed chat tool calls in their final `function_call` form
  (`clive/providers/general.py:508`, `:529`). Remove field-by-field copying;
  retain fragment ordering, call IDs, arguments, and optional `extra_content`.
- [x] Make `MetaAuth._apply_mint()` consume a response, never perform I/O
      (`clive/providers/meta_auth.py:126`). Call `_mint()` explicitly in login
      and refresh, passing the login deadline there. Reuse the account snapshot
      response.
- [x] Keep key precedence visible in `TerminalEditor._handle_key`
  (`clive/terminal/input.py:927`). Move search editing to a handler with an
  explicit consumed-key result, and backward word deletion to an editing
  operation. Preserve fall-through and whitespace behavior.
- [x] Give an open Markdown fence one state owner
      (`clive/session/rendering.py:663`). Move lexer, buffers, and repaint
      counters together. Flush and discard on close instead of resetting
      inactive fields; preserve incremental repaint order.

## Reviewed and retained

These are not removal tasks. Revisit only if the supported contract changes.

- `ToolSource.find_tool()` is a live callback, not a test-only alias. The
  session supplies it for rendering and journal replay
  (`clive/session/loop.py:902`, `:2405`, `:2457`); dispatch uses `find_entry()`
  for a different return type.
- `ConfigView` is a detached settings snapshot. Replaced workspace mode owners
  remain alive for in-flight calls. See `spec/configuration.md` and
  `spec/modes/workspace-directories.md`.
- `multi_tool_use.parallel` is a supported alias (`spec/multicall.md`).
  `ToolClient.responses_tools()` returns a copied list, not the catalog tuple.
- The injected ripgrep executor is a test seam, not another implementation.
  `WorkerThread.is_stop_requested()` and `is_stopping()` have different
  meanings. `consume_response()` adapts a session observer and cancellation
  checks.
- Clean-call and interactive Anthropic effort selection differ by design.
  Lazy transport for API-key authentication and the session login interface
  have application callers. Do not remove either as a test-only default.

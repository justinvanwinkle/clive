# Shell Interface

Status: IMPLEMENTED

## Purpose

Clive presents interaction with large language models as a terminal session. It
uses shell conventions rather than a dashboard, webpage, or collection of framed
panels.

## Supported Environment

- Clive uses ordinary terminal input and output for its base interface.
- Clive uses curses terminal capabilities for prompt editing. Curses does not
  own or redraw the session outside the active prompt.
- Clive supports Linux, macOS, and Windows Subsystem for Linux.
- Native Windows is not supported.
- Clive does not use Python async functionality. Future concurrent I/O will use
  threads and thread-safe queues.
- Clive requires a free-threaded CPython 3.15 build. Starting it on a build
  with the GIL enabled exits immediately with a message naming the requirement
  and how to install such a build.
- Before importing the application, the package entry point neutralizes
  environment-selected interactive pagers for every process Clive starts.
  Generic, Git, GitHub CLI, man, systemd, bat, delta, and AWS pager variables
  override inherited values with noninteractive settings. Descendants inherit
  the same settings. A command that explicitly starts a pager remains explicit
  command behavior.
- Worker infrastructure uses an explicit `Shutdown` owner. It accepts workers
  only before shutdown begins. Starting a worker atomically registers it with
  that owner, so shutdown cannot begin between adoption and thread startup.
  The owner signals every active worker before bounded waits and removes
  workers from its active registry when they finish. Its idempotent `close()`
  operation and context-manager exit enforce that signal-before-wait ordering.
  Failures from work, result release, stop, and close remain available from the
  owner after a worker exits. Worker completion is published only after its
  result-release hook and failure recording finish.
- Session logs record normal worker exits as well as failures. Shutdown steps
  log entry before cleanup and completion with elapsed milliseconds. Failed
  steps log the exception without changing its propagation. These steps cover
  worker stopping and waiting, AI sessions, provider clients, MCP servers,
  language servers, terminal restoration, and terminal-state snapshots. A start
  record without its completion identifies cleanup still in progress. A bounded
  wait returning does not mean its worker exited; timeout warnings and worker
  exit records distinguish those outcomes.
- A worker may declare other workers that must finish before its `finish()`
  hook runs. Dependency waits use the worker's shutdown timeout. Closing a
  worker that never started still publishes completion, so dependents do not
  wait on an event that can never occur.
- `WorkerThread.stop()` is the final stop template used by both process
  shutdown and selective worker stopping. It claims stop once, publishes the
  stopping state, then invokes `prepare_stop()`, `interrupt_work()`, and
  `wake_waiters()` in that order. Subclasses override only those primitive
  hooks and never `stop()` or call `super().stop()`. A failing hook is recorded
  with the `Shutdown` owner and does not prevent the later hooks from running.
  `is_stop_requested()` reports only that this worker's own stop has been
  claimed. `is_stopping()` additionally reports process shutdown that has
  begun but not yet reached the worker.
- One cancellable unit of worker activity owns one `WorkScope`. Cancellation
  is idempotent, reaches resources that are already blocking, and also reaches
  a resource published after cancellation won the race. Finishing one unit
  clears its scope so later cancellation cannot target completed work. An
  `InterruptibleThread` admits only one current scope and rejects new work once
  stopping begins. Its `interrupt_work()` hook cancels the current scope
  directly; it exposes no second worker-level cancellation operation.
- A `StreamReaderThread` reads one stream until it ends. Stopping it closes
  that stream, so a read blocked on it fails. A read failure after stop ends
  the worker normally; any other read failure is recorded with the `Shutdown`
  owner.
- The interactive terminal renderer is a worker registered with the process
  `Shutdown`. The renderer queues the operations it executes rather than
  decoding a second command interface on its thread. Command admission and
  insertion of its close command are atomic:
  every accepted command remains ahead of close and is processed under the
  normal coalescing rules, while commands submitted after close begins fail
  immediately. A renderer failure wakes synchronous command callers and
  remains available from `Shutdown`. The session signals and boundedly joins
  its session worker before closing the renderer, then restores terminal input
  mode only after the renderer exits. A standalone `read_input()` call owns a
  local `Shutdown` for its private renderer.
  The renderer declares the session worker as a `WorkerThread` dependency.
  Shared worker close waits for dependencies before invoking the renderer's
  `finish()` hook, which places close after the producer's final accepted
  command. Simultaneous shutdown signals therefore cannot discard cancellation
  output or close the terminal underneath the session worker.
- The interactive session worker is registered with the same process
  `Shutdown`. It owns prompt readiness, input handoff, and the provider and
  shell cancellation resources for its session. Each input boundary installs
  a fresh `WorkScope` and publishes both resources through `blocking_on()`, so
  cancellation reaches work submitted just before execution as well as work
  already blocked in provider or shell I/O. Shutdown cancels the current scope
  and wakes a worker waiting for input. Once stop begins, queued input cannot
  start another turn. Worker failures remain available from `Shutdown`; `/new`
  and `/restart` are intentional outcomes returned to the interactive caller
  and are not recorded as failures. Waiting for a session worker to exit is
  bounded by `[timeouts].thread_shutdown_seconds`.
- Editor activity wakeups do not count as submitted work. After an interrupted
  turn reaches the next idle input boundary, another interrupt cannot cancel
  that fresh turn before the user submits it.
- The package entry point catches unexpected exceptions raised while importing
  or running the application. It writes the traceback followed by `Restart
  with: COMMAND`, where `COMMAND` is the original invocation quoted for safe
  shell reuse, then exits with status 1. `SystemExit`, `KeyboardInterrupt`, and
  other intentional `BaseException` outcomes pass through without restart
  guidance.

## Session Behavior

See [Model exchange](model-exchange.md) for how request snapshots are prepared
and shared within a session.

- Running `clive` starts a line-oriented read-evaluate-print loop in the current
  terminal.
- Unless `-q` or `--quiet` is passed, startup prints a compact identity block
  with the Clive version, current provider and model, authentication status,
  session directory, and current reasoning effort when the provider supports
  configurable reasoning effort. The title and
  values use color when color output is active; labels stay visually secondary.
  The block prints after the startup source-file report below, so it is the last
  startup output before the first prompt.
- Startup displays and writes a `<clive>` fragment to `prefix.log` listing
  every startup
  source file that was read: packaged defaults, the user configuration when
  present, the selected system prompt, and the selected repository instruction
  file when present. The system-prompt entry is labeled `included in model
  instructions`. The repository-instruction entry is labeled `included in
  this model report`. Both carry a digest of the bytes sent. The fragment also
  lists the tool names offered to the model with a
  digest of their schemas. When tools are offered it also names the provider
  and model that classify Context Triage candidates and the token threshold
  above which a tool result becomes one. It gives the model the working
  directory and the
  contents of the selected repository instruction file. That file's contents
  display with markdown styling; the file list, digests and tool names display
  literally, so a markdown marker inside a path or a tool name stays as
  written. Every request includes
  this report without adding it to provider conversation history. It is audit
  metadata, so restart redraw does not display it, and
  `-q` or `--quiet` suppresses its initial display with the rest of the startup
  output.
- Clive records response-usage metadata as JSON message items containing XML in
  `meta.jsonl` inside the session directory. Metadata is never written to
  terminal output, `conversation.jsonl`, or `prefix.log`.
- Clive appends durable JSON records to `terminal-state.jsonl` in the session
  directory at startup and on every exit path after terminal restoration was
  attempted. An interactive session also records the terminal state immediately
  before raw input mode is restored. Each record identifies its event and UTC
  timestamp and contains the same platform, encoding, dimensions, descriptor,
  process, terminal environment, screen-capture scope, and termios information
  exposed by `tty_info`. Descriptor termios includes all flags, baud rates, and
  control characters. Failure to inspect or write this diagnostic is logged and
  does not replace the session's result or error.
- `clive tail FILE` translates FILE's existing raw XML fragments or JSONL
  message items to ANSI-colored terminal text and follows appended records
  until interrupted. Assistant `output_text` in a JSONL item is raw Markdown,
  which Clive escapes and renders as response text.
- Terminal output uses ANSI color when standard output is a terminal,
  `[display].color` is true, and `NO_COLOR` is unset. Redirected output contains
  no color escapes.
- Colored output uses 24-bit RGB escape sequences without 16-color or
  256-color fallbacks.
- Response tables are GFM pipe tables in the Markdown text. In color mode
  Clive draws each one as a client-side ASCII table fitted to the terminal
  width, wrapping cells as needed. Outside a fenced code block, a line whose
  first non-blank character is `|` is a candidate header row and is held
  until the next line arrives. When that line is a delimiter row with the
  same cell count, a table starts; otherwise both lines render as ordinary
  Markdown. A delimiter row contains a pipe, and each of its cells is one or
  more `-` with an optional `:` at either end. Requiring the header's leading
  pipe lets every other line stream as it arrives.
- The delimiter row sets column alignment: `:--` left, `:-:` centered,
  `--:` right; a cell with no colon is left-aligned. The header follows its
  column's alignment.
- Each following line containing `|` is a body row. The table ends at the
  first line without `|`, including a blank line, and at the end of the
  enclosing element; that line then renders as ordinary Markdown. Leading
  and trailing pipes on the delimiter and body rows are optional. Cells split
  on unescaped `|`, `\|` is a literal pipe inside a cell, and cell text is
  trimmed. Cell text renders literally: no inline Markdown styling applies
  inside a cell.
- A table with no body rows draws only its header. A row with more cells
  than the header adds unnamed columns; a row with fewer leaves the missing
  cells empty. A table with more columns than the terminal can fit displays
  its source lines as plain text instead, and the lines after that render as
  ordinary Markdown. No pipe table is invalid: a line either belongs to a
  table or renders as ordinary text.
- Where the output stream can replace text in place, Clive draws the header
  as soon as the delimiter row arrives and redraws the table after each
  complete row. Otherwise it writes the finished table once when the table
  ends.
- Nonempty submitted user text uses cyan (`#56b6c2`) on a full-width teal
  background (`#183f48`). Every explicit or wrapped input row receives the
  background, including attachment references. Live display and history replay
  use the same style without labels, divider rows, or extra blank padding.
  Model response text remains light grey. Active draft text keeps the terminal
  foreground and its separate editor background. The input background does not
  extend into subsequent output. No-color display preserves plain input text.
- Where a provider streams a summary of the model's reasoning, Clive displays it
  as it arrives, in dark grey (`#555555`), dimmer than response text, so a long
  pause before the first response token shows progress rather than nothing.
  Providers that supply no summary display nothing extra.
- Sending a request immediately draws a waiting strip across the line below
  the submitted text, which is the line the response will stream into. The
  strip clears as soon as anything is displayed and returns whenever the
  display stays quiet for half a second, so a model still working looks
  different from one that has stopped.
- The strip animates a wave packet in a box whose width is the terminal's. It
  is drawn only in cell background colors, so it is not drawn at all when
  color output is inactive, and a cell with no packet in it takes the
  terminal's own background rather than a color of its own, so the strip
  clears the row it occupies instead of tinting it. The packet's phase is
  derived from wall-clock time, so it continues across turns, sessions, and
  process restarts without resetting or requiring journaled animation state.
- When a wait begins, Clive counts every staged, unstaged, and untracked path
  reported by Git's short status. The animation speed is `1` for no modified
  paths and `ln(count) + 1` otherwise. A Git failure or a status operation that
  exceeds `[timeouts].git_status_seconds` (default 1) counts as no modified
  paths. Git status runs on the session worker, never the renderer thread.
- `[display].waiting_indicator` turns the strip off. It is display only: it
  never enters `prefix.log`, `conversation.jsonl`, or a replay, because it
  reports on the session rather than belonging to it.
- Interactive input has a subtle activity marker in a two-column left gutter.
  A dim `·` indicates idle. A rotating ASCII character indicates work.
  A static `?` indicates a command selection that awaits user input.
  Independent background work takes precedence over the waiting state.
- Activity includes foreground and queued session work, running background
  tools and subagents, compaction, and executing cache-upgrade requests.
  Idle service threads, armed cache timers, and completed jobs awaiting
  acknowledgment do not keep the marker active.
- `[display].activity_frame_seconds` sets the animation and activity polling
  interval. Its default is 0.25 seconds. It must be finite and positive.
  Idle and waiting states do not redraw unchanged input on every poll.
  The marker also works without color and with the waiting strip disabled.
- Only the live draft reserves the gutter. Wrapped draft rows retain a blank
  gutter, and terminals narrower than three columns omit it.
  Submitted input and command output retain their original layout and content.
  The activity marker never enters the transcript or journal replay.
- Response text is Markdown. `conversation.jsonl` keeps the raw text; the
  provider stream and `prefix.log` hold it escaped inside Clive's
  `<response>` element. Only terminal display formats it. In color
  mode Clive styles these constructs as text arrives: ATX headings, bullet
  lists, ordered lists, task lists, blockquotes, horizontal rules, `**bold**`,
  `*italic*`, `~~strikethrough~~`, `[label](url)` links, backtick inline code,
  backtick fenced code blocks, and pipe tables. A code fence opens with three
  or more backticks. Its closing line has the same indentation, at least as
  many backticks, and only optional trailing whitespace. Shorter backtick
  runs and fence-like lines with trailing text remain literal code, allowing
  a four-backtick block to contain triple-backtick examples. After the closing
  fence, ordinary Markdown styling resumes. Text inside a fenced code block
  is never a table.
- A fenced code block whose opening fence names a known language is syntax
  highlighted as it streams, each line colored as soon as it arrives.
  Highlighting a line re-reads the block before it, so Clive gathers more lines
  per pass as a block grows. This keeps the cost per line flat and leaves only
  long blocks displaying a bounded number of lines behind. A block whose fence
  names no language, or names one Clive does not know, streams in the flat code
  color instead.
- `[display].pygments_style` selects the Pygments style used to syntax
  highlight named fenced code blocks. Its default is `one-dark`, and an
  unknown style is rejected while loading configuration.
- A construct left open, such as an unterminated block comment, has no settled
  color until the line closing it arrives. Where the language reports the open
  construct as an error, Clive holds those lines back and shows them only once
  the construct closes, so it never displays a color it is about to change.
- Where the language instead resolves an open construct confidently but wrongly,
  re-reading the block changes the color of lines already displayed. Clive
  repaints those lines as soon as a later line settles them, rather than waiting
  for the closing fence. It skips the repaint when the colors already agree,
  when the terminal cannot replace output, and when the displayed lines are
  taller than the screen and have scrolled beyond reach; skipping loses only the
  correction, never the text.
- Marker characters are replaced rather than displayed. Heading prefixes and
  fence marker lines are dropped. A closing fence emits a blank separator line
  so consecutive code blocks have visible boundaries. Every bullet marker
  renders as one styled
  `-`, an ordered marker as its number, and a task marker as `[x]` or `[ ]`
  with completion shown in the success color. A blockquote renders a styled
  bar and colors the rest of its line, a horizontal rule fills the terminal
  width, and a link shows its label styled like a `<ref>`. Markdown links and
  URL references retain valid HTTP, HTTPS, and mailto targets as OSC 8 terminal
  hyperlinks, so a supporting terminal can open the label. File references and
  scheme-free Markdown link targets become absolute, percent-encoded `file:`
  hyperlinks relative to the process working directory. Their targets need not
  exist yet. A scheme-free link target that is a path followed by `:N`,
  `:N:M`, or `#LN` links to the path without that suffix and keeps the label
  as written. Invalid targets and other schemes remain styled plain text.
  Outside fences and code spans, Clive also links bare references in
  whitespace-delimited words. A leading `(` or `<` stays outside the label.
  A word starting with `http://`, `https://`, or `mailto:` is a URL; trailing
  `.`, `,`, `;`, `:`, `!`, `?`, `>`, and an unbalanced `)` stay outside it,
  and the URL runs to the next whitespace even across Markdown marker
  characters. Any other word, without trailing `)`, `>`, `,`, `;`, `:`, and
  `.`, is a path reference when it is a colon-free path, optionally followed
  by `:N` or `:N:M`, whose path contains a letter or digit and either holds a
  `/` or ends in `.` plus one to eight letters or digits. It links only when
  the path exists relative to the process working directory, checked with one
  `stat` per candidate; otherwise it stays plain text. A path reference or a
  URL renders in the link style with the label as written. A code span whose
  entire content is one existing path reference renders in the code color,
  underlined, as a `file:` hyperlink; any other code span stays plain code.
  Because the last word of streamed text may still grow into a reference,
  it is displayed when the whitespace, newline, or Markdown marker ending it
  arrives, when its element ends, or once it exceeds the inline length limit.
  Hyperlink control sequences occupy zero display columns. Cursor tracking and
  wrapping count only the visible label, while preserving the control bytes
  sent to the terminal. Streaming a link with an active input draft must not
  insert gaps, overwrite surrounding text, or move the draft incorrectly.
  A newline following an exactly full output row advances to the next row only
  once, even when an intervening editor redraw already materialized the wrap.
  Leading indentation is preserved so nested lists stay aligned.
- Markdown styling applies to `<response>` and `<reasoning>` text, including
  text inside `<span>`, and never to `<call>`, `<command-output>`,
  `<diff>`, `<ref>`, or `<clive>` content.
  Line constructs resolve within one line, a fence within one block, and a
  table within its rows; no construct spans an element boundary. Chunk
  boundaries in the stream can
  delay display but never change what is displayed. An unpaired marker, an
  emphasis pair enclosing leading or trailing whitespace, and any construct
  still open past an internal length limit render literally, as does all
  other Markdown syntax.
- Model responses and Clive runtime messages are legal XML fragments. In color
  mode, Clive incrementally parses the fragments and renders their text and
  presentation elements. In no-color mode, it parses the same XML and prints
  the decoded text of every element with no SGR or OSC sequences. Markdown
  markers stay as written, pipe tables print as their source lines, a
  `<diff>` prints its unified diff text, and a `<call>` uses the same
  human-readable invocation summary as color mode. Copy-tool calls summarize
  text arguments by byte count. A `<command-output>` element prints
  `[command output: PATH]` instead of the artifact's bytes, because those
  bytes carry the command's own escape sequences. Malformed tool calls and
  tool-result fragments report a display error without dumping their contents.
  Other malformed XML degrades to raw passthrough without escapes.
- Clive's system prompt requires readable prose with normal word spacing in
  responses and prose-bearing tool arguments, including subagent tasks and
  retention summaries. Concision shortens wording rather than joining separate
  words. Exact code, paths, commands, and quoted data remain unchanged.
- Clive's system prompt requires direct corrections without self-congratulation,
  agreement padding, partial-defense language, mistake retrospectives, or
  appeals to a defect being pre-existing. Clive admits its own mistake in one
  short sentence, gives any needed correction, and stops. When a user's factual
  claim is clearly wrong, Clive gives the short correction and reason first,
  states that it will verify in case the relevant state changed, and performs
  that verification in the next tool round. When fewer than 20 lines of code
  can directly show evidence or a completed change, Clive quotes only that code
  without surrounding commentary. Clive states technical facts impersonally
  rather than narrating its choices or actions in first person; the required
  brief admission of a mistake is the exception. Each sentence or bullet states
  one fact, with nested bullets reserved for direct supporting facts. Formatting
  constructs are used only when they improve understanding. Responses report
  only facts needed to answer the user's request or support the user's next
  decision. Test reports state the number run and identify any failures.
- Secondary information provided only for reference uses dark grey. Paths,
  working directories, hyperlinks, and metadata do not warrant cyan or another
  bright color merely because they are references. Reserve brighter colors for
  information that needs attention or action. This rule applies to
  Clive-authored presentation; command output retains its native colors and
  control sequences.
- Routine tool calls, tool results, and Clive runtime messages use a muted
  medium grey so they remain legible without competing with user and model
  text. Tool names remain bold within that muted palette. An explicit `<span>`
  may supply an actionable status color. Command output is exempt because it
  preserves the command's own terminal colors exactly.
- Model output is untrusted, so rendering degrades instead of failing. A
  `<span>` with a missing or invalid color renders with its parent style.
  A pipe table the terminal cannot fit displays its source lines. Providers
  deliver raw text and reasoning events. Session rendering escapes those
  events before they reach the renderer, so model
  text cannot produce malformed XML. Malformed XML in a Clive-authored
  fragment is a Clive defect and switches the remainder of that fragment to
  raw passthrough, including text buffered for an open diff, so the
  defect stays visible. An unfinished copy-tool call reports an incomplete
  invocation instead of showing its arguments.
- Interactive input has no prompt marker. Every row in the active text-entry
  area has a very dark grey (`#181818`) background.
- Clive loads packaged defaults from `clive/default.toml`, recursively merges
  the user configuration at `$XDG_CONFIG_HOME/clive/clive.toml`, then merges
  the project configuration at `./.clive/.clive.toml`. Later layers override
  earlier layers. When `XDG_CONFIG_HOME` is unset, empty, or relative, Clive
  uses `~/.config/clive/clive.toml`. Missing user and project files are allowed.
- `--config PATH` loads `PATH` instead of the default user configuration. A user
  file can override any default key without repeating sibling keys.
- `[model_aliases]` maps short names to `PROVIDER/MODEL` targets or other
  aliases. Chains resolve after all configuration layers merge. Cycles and
  unknown targets fail with the alias chain. User and
  project aliases merge by name, with project values taking precedence. Names
  are letters, digits, underscores, or hyphens, starting with a letter; targets
  must name a configured provider and a non-empty model ID. Invalid definitions
  fail config loading. Qualified IDs always bypass aliases.
  `clive/default.toml` defines `opus`, `fable`, `sonnet`, `haiku`, `sol`,
  `terra`, `luna`, and `astra` for the current models of each family; user
  and project files can redefine them.
  A target such as `astra@fast` or `sol@ultrafast` applies the requested
  [Codex tier](providers/codex-subscription.md#responses-api) after resolving
  the base alias. It replaces any inherited Codex tier. If an override
  selects a different provider, Clive leaves that target unchanged.
  All packaged Fast and Ultra Fast aliases follow base alias overrides.
  These options do not change standard aliases or role defaults.
  Role defaults are `frontier = "astra"`, `utility = "sonnet"`, and
  `cheap = "luna"`. Overriding a family alias also changes roles that target
  it. A role can instead target a different alias or qualified model directly.
- Provider `model` settings accept short aliases and resolve them after all
  configuration layers merge. An alias must target that same provider;
  other values remain literal model IDs. See `[codex].model` in
  `clive/default.toml` for the packaged selection.
- `[models.provider_aliases]` maps local provider IDs to catalog IDs for
  listings and metadata lookups. Entries merge by local ID. Each lookup
  applies one mapping and leaves unmapped IDs unchanged. Both IDs must be
  nonblank strings. This does not change the provider used for requests.
- Set API versions and beta headers in the provider, transport, MCP and
  quota sections of `clive/default.toml` or override them in user or project
  configuration. Version and beta tokens must contain only visible ASCII
  without spaces. The Anthropic beta list must be nonempty. Quota API
  versions must start with an ASCII letter or digit and may contain ASCII
  letters, digits, dots, hyphens and underscores.
- `clive models` also prints configured aliases and their qualified targets
  in a separate section. A provider argument filters both catalog entries
  and aliases. Aliases remain visible even if their target is absent from
  the catalog or hidden by the default suppression filters. `--all` changes
  catalog filtering only; the models tool still returns qualified IDs.
- `--model PROVIDER/MODEL` overrides the configured primary provider and model
  for a new session without changing configuration files. When resuming an
  existing session, its provider must match the saved provider. `--model ALIAS`
  resolves the configured alias before selecting the provider and model. An
  unknown alias fails with an error.
- `--effort LEVEL` selects reasoning effort for an interactive session without
  changing configuration files. It accepts `none`, `low`, `medium`, `high`,
  `xhigh`, and `max`, and maps the requested level to the selected model's
  nearest supported native level, with ties choosing the lower level. For
  example, `max` maps to `xhigh` when that is the model's highest supported
  level. The startup banner shows the effective level.
- The startup banner labels the absolute user configuration path `user config`,
  even if the optional file does not exist yet. With `--config`, it shows the
  selected file rather than the default location. `--quiet` hides the banner.
- `/model` reports the primary AI's current model as `PROVIDER/MODEL`.
  `/model PROVIDER/MODEL` changes the model for subsequent requests in the
  running session without restarting or changing configuration files, but only
  within the current provider. An unqualified name matching a configured alias
  resolves to its target first; other unqualified model IDs use the current
  provider. Aliases targeting another provider obey the same provider lock.
  A different provider is rejected before creating a client or changing history,
  tools, or compaction. The error identifies both providers and directs the
  user to keep the current provider or start a separate session. Same-provider
  model changes leave conversation items and read baselines untouched. Existing
  children retain their captured model; new children use the selected model.
  When the new model does not support the current effort, or its options are
  unavailable, Clive clears the effort and reports the change.
- `/effort` reports the primary AI's effective reasoning effort. `/effort LEVEL`
  changes subsequent requests in the running session and reports the selected
  level. It accepts only the selected model's supported native levels and
  rejects unsupported levels without mapping them. Usage and completion show
  only the selected model's supported native levels. A nonreasoning model omits
  effort controls. Unknown capabilities fail rather than sending an invented
  native value. Anthropic clients initially report effort as unavailable until
  explicitly set. Legacy models that use token budgets have no native effort
  choices. Sonnet 5.5 does not offer `none` as an interactive effort.
- Interactive completion proposes `PROVIDER/MODEL` names from the current
  provider's existing model catalog after `/model `, using the same default
  suppression filters and qualified names as `clive models PROVIDER`.
  It proposes supported effort levels after
  `/effort `. The [completion snapshot contract](completion.md) describes
  discovery, model changes, and retries.
- Completion menus display at most eight candidates plus a remaining-count row.
  Up and Down traverse every matching candidate, wrap at both ends, and scroll
  the visible candidate window to keep the active selection on screen.
- `clive --install-tools` installs managed language-mode tools other than Go
  without starting their language servers, installs managed jaq and ripgrep,
  fully
  initializes every enabled MCP server,
  loads its complete tool list, closes the MCP connections, reports elapsed
  time, and exits. Python's externally configured servers require no managed
  installation. MCP loading is bounded by
  `[tools].install_timeout_seconds` (default 600).
- `clive call --model ALIAS|PROVIDER/MODEL [PROMPT]` performs one logical
  generation through the provider layer, without the agent/session loop.
  `--model` is mandatory, including when configuration selects a default
  provider/model. Role aliases and qualified IDs use the same resolver as
  sessions. Authentication and token refresh use existing provider settings.
  Authentication may update credentials, but call does not create session
  directories, history, transcript files, request recordings, or resume state.
  It does not discover or read system/project instruction files, initialize
  MCP servers, expose tools, execute tool calls, or start subagents.
  Configuration files still merge normally. Missing instruction files do not
  prevent a clean call. Existing Claude OAuth billing/identity blocks remain
  part of provider authentication, not caller or Clive agent instructions.
- Call input comes from the positional prompt or stdin through EOF. Nonempty
  stdin and a positional prompt conflict. Empty redirected stdin does not
  conflict with a prompt. Missing or whitespace-only input fails. No input
  opens an interactive UI. Text input preserves its original characters.
  `--input-format text|json` defaults to text. JSON input is one object with
  a required nonempty `messages` array, optional `system` string, and optional
  positive integer `max_tokens`. Each message contains only `role` and
  `content`. Roles are `user` or `assistant`; content is a string. The command
  rejects unknown fields, duplicate keys, non-JSON constants, unsupported
  roles/content, and messages containing no non-whitespace text. A caller
  system string is the only application-level system instruction added.
  `--max-tokens` overrides the provider's output limit but conflicts with
  `max_tokens` in JSON input. Codex's subscription adapter rejects output
  token overrides explicitly because its endpoint contract does not establish
  support. Chat Completions uses the endpoint's native token-limit field;
  Responses uses `max_output_tokens`; Anthropic uses `max_tokens`.
- Call `--effort` accepts `none`, `low`, `medium`, `high`, `xhigh`, and `max`.
  Its default is `[call].reasoning_effort`, initially `medium`. Resolution
  uses the selected model's verified native capabilities, not the session's
  configured native effort. The nearest native level wins; ties choose the
  lower level. `none` disables reasoning when supported and otherwise uses
  the lowest supported level. A nonreasoning model omits effort controls.
  Unknown capabilities require model-catalog declarations and fail rather
  than sending an invented native value. Current Astra maps `none` to `low`;
  Luna supports `none`. Current Sonnet 5.5 maps `none` to `between_tools`
  thinking with low native effort. Since clean calls expose no tools, this
  prevents up-front thinking. Opus 5.5 cannot disable thinking and maps `none`
  to low effort. Meta Wonder maps `none` to `minimal`. Higher public levels
  saturate at a model's highest supported effort. Legacy Anthropic thinking
  uses `[anthropic.thinking_budgets]`: low 1024, medium 4096, high 8192,
  xhigh 16384, max 32768 tokens. Its budget stays below the output token limit;
  a limit too small for the minimum thinking budget fails.
- Call stdout defaults to raw streamed model text. It does not render
  Markdown, escape XML, add newlines, or print reasoning/startup/progress.
  Session consumers alone turn provider events into XML transcript fragments;
  model text remains unchanged at the clean-call boundary. Providers may
  retain output internally, but text mode adds no complete CLI response buffer.
  `--output-format json` buffers text and publishes one result envelope after
  generation. It contains `model` as a qualified ID, `effort` with requested
  and effective adapter selections, `text`, `status`, and `usage`. An adapter
  selection can combine a native effort with a thinking mode; Sonnet's `none`
  selection uses the mode described above. Unavailable usage
  is null, not fabricated zero. Status is `completed`, `incomplete`, or
  `refused`. JSON output formatting does not constrain the model's answer.
- Call `--response-format json` and `--response-schema FILE` select native
  provider response constraints without injecting format instructions.
  These options are independent of `--output-format json`. Unsupported
  provider constraints fail explicitly. A schema implies JSON model output.
- Call diagnostics go to stderr. Usage errors exit 2; generation, transport,
  output, refusal, and truncation failures exit 1. Ctrl+C exits 130. Unexpected
  tool requests fail and never trigger execution or a continuation request.
  A failed streamed call may leave partial stdout; callers must check exit
  status. JSON mode publishes no partial envelope on transport failure.
  `--timeout SECONDS` overrides `[call].timeout_seconds` (default 300), and
  must be finite and positive. A scoped process timer bounds capability lookup,
  authentication, generation, and output after input/configuration loading.
  It restores the previous signal handler on exit and rejects an already
  active process timer. Cancellation also closes pending stream resources and
  retry waits. Call rejects session/resume, quiet/verbose, tool-install,
  quota, and model-listing options rather than silently ignoring them.
- `-p INSTRUCTIONS` or `--prompt INSTRUCTIONS` sends one prompt to the
  configured model, prints only its final response without the startup block,
  and exits. Reasoning, tool calls, and tool results remain recorded but are
  hidden unless `-v` or `--verbose` is also passed. It does not read standard
  input or print a resume command. The model override and resume options remain
  available, while `tail` and `models` reject it.
- When tools are enabled and the model supports them, `-p` exposes the
  `stderr` tool to the primary model. It accepts non-empty `text` plus the
  ordinary tool key and resource expectation. The tool writes the text
  verbatim to stderr, adds a newline only if absent, and flushes before
  returning success. These progress updates remain visible without `-v` and
  never write to stdout. They are separate from the final response and need
  not match `--response-schema`. Cancelled calls do not write; write or flush
  failures return tool errors rather than reporting successful delivery.
  Interactive sessions and subagents do not receive this tool.
- `-p` accepts `--response-format text|json`; the default `text` preserves the
  existing rendered response. `--response-schema FILE` reads a JSON Schema
  object from a local JSON file and implies JSON output when no format was
  selected. Explicit `text` with a schema is invalid. Both options require
  `-p`; schema files are parsed before starting the session.
- If the one-shot turn fails, Clive reports the error on stderr and exits
  nonzero in either format. Text already streamed before a failure may remain
  on stdout. An interrupted one-shot command does not exit successfully.
- JSON output is an API contract, not just a prompt instruction. OpenAI
  Responses requests use `text.format`, Chat Completions requests use
  `response_format`, and Anthropic schema requests use `output_config.format`.
  Schema mode sends the supplied schema through that native field. Unsupported
  formats fail explicitly rather than falling back to a prompt-only request.
  Endpoint/model rejection remains an error even for compatible API protocols.
  Responses (including Codex) and Chat Completions adapters accept JSON mode
  and schema mode. Anthropic API adapters accept schema mode, not unstructured
  JSON mode.
- Structured one-shot mode replaces the terminal XML output instructions with
  JSON instructions without changing tool use or normal interactive sessions.
  It buffers the final assistant result, requires successful completion, parses
  exactly one JSON value, and writes that value followed by a newline to stdout.
  While background work is active for the primary AI, requests omit the
  provider response-format constraint so the AI can end an intermediate turn
  to wait for completion without capturing or publishing a final JSON response;
  once active background work finishes, structured requests resume and
  retention-only rounds with commentary-phase text continue to the final
  structured response.
  XML wrappers, Markdown fences, non-finite numbers, empty responses, and extra
  trailing documents are rejected rather than repaired. Intermediate answers,
  tool output, startup notices, and `-v` diagnostics cannot contaminate stdout;
  diagnostics go to stderr and session artifacts remain available.
  Refusal, truncation, interruption, malformed output, and request failure exit
  nonzero without publishing a partial JSON result. Schema shape is enforced
  by the provider API; local validation checks JSON syntax and response
  completion, not a separate implementation of JSON Schema. Clive does not
  fetch schema references.
  Chat Completions tool calls normally merge by their stream index. Complete
  indexless calls, as emitted by Google's compatible endpoint, retain distinct
  IDs and arrival order. They require an ID, function name, and JSON-object
  arguments; ambiguous fragments and repeated indexless IDs fail explicitly.
  Tool-call `extra_content`, including Google thought signatures, survives the
  conversation round trip. A tool-call turn may finish with `tool_calls` or
  `stop`; truncation and missing `[DONE]` remain failures.
  Runtime exceptions propagate to the package entry point, which reports the
  exception type, traceback, and chained causes on stderr and exits with status
  1. Structured output does not convert runtime failures into argument errors
  or print argparse usage. Invalid command-line options and schema files remain
  argument errors with status 2.
- `clive models [PROVIDER] [--all]` and `/models [PROVIDER] [all=True|False]`
  list model identifiers for configured providers. Omitting PROVIDER lists
  every configured provider. Codex uses the OpenAI catalog. A named general
  provider absent from the catalog falls back to its configured model.
- Catalog downloads request gzip compression and accept gzip or uncompressed
  JSON responses. Other content encodings fail explicitly. The CLI writes a
  fetching status message to stderr before listing; stdout remains model IDs
  and aliases. The request timeout bounds socket waits, not total download time.
- Both commands use the same explicit suppression list, `SUPPRESSED_MODELS`
  in `clive/constants.py`. This is a maintained recommendation policy, not an
  inferred benchmark ranking, age cutoff, or automatic newest-model rule.
  Listed retired models and their dated snapshots or `-latest` aliases are
  hidden by default. An explicitly listed snapshot or alias does not hide
  its unsuppressed base or sibling variants. Distinct budget and specialist
  variants require their own entries; unknown agent models and provider
  names are retained.
- An **eclipsed model** is a model that Clive's maintained selection policy
  has replaced with a preferred model for the same coding-agent role. It need
  not be retired or unavailable. Eclipsed models are hidden by default, even
  when the provider still advertises them. This is a recommendation decision,
  not a claim that the replacement wins every benchmark or costs less.
  A newer version number alone does not establish eclipse. Review capability,
  cost, latency, context limits, and specialized behavior; preserve a distinct
  budget role explicitly rather than assuming all older models are
  interchangeable. Minor variants of the same lineage do not earn separate
  default entries just because they advertise a specialization: prefer one
  canonical identifier unless a concrete, approved use case warrants another.
  All other variants remain accessible with `--all`. Adding a provider includes
  reviewing its catalog and recording known eclipsed models, duplicates, and
  non-agent entries in the
  shared suppression policy, with regression coverage for default and all.
- **Duplicate names** are aliases or snapshots deliberately omitted in favor
  of a selected identifier. **Non-agent models** target workloads outside
  Clive's coding-agent conversation, such as embedding, image/audio/video
  generation, or a separate live/research API. Neither category implies that
  the model is eclipsed. Unknown models remain visible pending review.
- Google's reviewed role replacements are `gemini-3.1-pro-preview` for
  `gemini-2.5-pro`, `gemini-3.8-flash` for the listed older Flash models, and
  `gemini-3.5-flash-lite` for the listed older Flash-Lite models. The
  Pro custom-tools variant is hidden in favor of the canonical Pro identifier.
  The entire Gemma family is excluded from the default recommendation list,
  including future versions; it remains available with `--all`.
  Generic Flash aliases are hidden in favor of explicit versions.
  Listed media/live/computer-use variants and
  the embedding, Lyria, Veo, and Deep Research families are suppressed. Future
  agent models and unreviewed variants are not hidden by a version heuristic.
- xAI's reviewed shortlist keeps `grok-4.7` for general coding, `grok-4.3`
  for its cheaper one-million-token context, and `grok-build-0.1` for budget
  coding. Grok 4.5, 4.6, and the listed 4.20 variants are suppressed. The
  Code Fast and Build latest aliases are hidden in favor of explicit selected
  identifiers. The 4.20 multi-agent endpoint is outside this client tool-call
  path; Imagine and Voice families are non-agent exclusions. `--all` restores
  every entry, and unknown future agent models remain visible.
- The approved default selection also suppresses duplicate model names and
  non-agent families. `SUPPRESSED_MODEL_PREFIXES` explicitly identifies
  OpenAI image, realtime, and embedding families and Mistral's Voxtral family,
  including future versions. This is a coding-agent selection policy, not a
  claim that those models are bad at their specialized tasks.
- The approved Anthropic shortlist is Fable 5.1, Haiku 5.5, Opus 5.5,
  and Sonnet 5.5. Haiku 4.5, Opus 5, and Sonnet 5 are suppressed in favor
  of their 5.5 versions.
- The approved OpenAI shortlist is GPT-6 astra, luna, and sol; GPT-5 nano and
  GPT-5.3 Codex Spark have no exemption. Older generations remain explicitly
  listed rather than excluded by an open-ended version comparison. GPT-5.6 and
  its luna, sol, and terra variants are suppressed. Mistral's current default
  listing retains `mistral-medium-latest`; listed older lineages and its `2604`
  snapshot are suppressed. Future agent models outside the listed lineages
  remain visible until the policy is reviewed.
- The reviewed Bailian token-plan shortlist keeps `MiniMax-M2.5`,
  `deepseek-v4-pro`, `deepseek-v4.1-flash`, `glm-5.3`, `kimi-k2.7-code`,
  `qwen3.8-flash`, `qwen3.8-max`, and `qwen3.8-max-preview`. Listed older
  DeepSeek, GLM, Kimi, and Qwen 3.6/3.7 identifiers are eclipsed. Its
  HappyHorse video, Qwen-Image, and Wan families are non-agent exclusions
  rather than eclipsed models, and are suppressed by family prefix under both
  the `bailian-token-plan` and `alibaba-token-plan` provider names.
- The CLI's `--all` and the builtin's `all=True` bypass suppression completely.
  The shared listing function has `all=False` by default. `/models all=False`
  explicitly selects the default. Unsupported providers, malformed arguments,
  and catalog failures report errors; the builtin returns to the prompt.
  An empty builtin result says that no models match. `--all` is rejected for
  CLI operations other than `models`.
- Suppression affects these listings and model completion, not authentication,
  explicit model selection, pricing lookup, or subagent execution. Listing
  a model does not certify tool support or access through the configured
  endpoint/account. Neither command sends a model request or probes access.
  `/models` is included in help and command-name completion; its output does
  not enter model conversation history. Catalog requests retain the configured
  model-catalog timeout.
- The AI-callable `models` tool exposes the same listing and suppression
  policy as the CLI and `/models`, without invoking a shell. Its optional
  `provider` selects a configured provider; `all` is a boolean defaulting to
  false. Results contain a JSON `models` array of qualified identifiers, and
  terminal display lists one identifier per line. Invalid arguments and
  catalog failures produce tool errors without ending the agent turn.
- `models` is registered with the ordinary built-in tools, so it is advertised
  in provider schemas and uses normal tool dispatch, expectations, filtering,
  recording, and background execution. Workspace subagents receive it through
  normal tool composition; read-only subagent permissions are unchanged.
  Each invocation owns a fresh catalog to avoid sharing mutable catalog state
  between background calls. Catalog I/O retains its configured timeout;
  cancellation is checked before and after listing, but does not interrupt
  a catalog request already blocked in I/O.
- `clive --quotas` loads configuration, checks every configured provider, prints
  one result per provider, and exits without creating or resuming a session.
  Setting `[xai].enabled = false` removes xAI from available providers,
  including quota checks, model listing, and doctor checks. Its default is true.
  Remove model aliases and selections that reference xAI when disabling it.
  `--quota` is an explicit alias for `--quotas`. `clive --quota --json` prints a
  JSON array instead of the terminal report. `--quotas --json` behaves
  identically. `--json` requires quota mode. Each array entry contains
  `provider`, `status`, `plan`, `windows`, `balances`, `detail`, and
  `reset_credits`. Windows contain `label`, `used_percent`, and `reset_at`.
  Balances contain `currency` and `total`, preserving balance strings. Reset
  credits contain `available`, `applicable`, `entries`, `detail`, and `notice`.
  Each credit entry contains `title`, `status`, `expires_at`, and
  `supported_by_plan`. Absent scalar values are JSON null. Absent windows,
  balances, and credit entries are empty arrays. No configured targets produce
  an empty top-level array. Failed and unavailable providers remain in the
  array. JSON retains the normalized provider data, not original HTTP responses
  or terminal-only progress bars, relative times, and projections. Timestamps
  retain their normalized strings. JSON mode still updates quota snapshots.
  Standard output contains only JSON, without color or terminal formatting. For
  the configured `google` provider, Clive runs `agy-auth usage --all --json`
  (and still accepts `agy` tab-separated `/usage` output). It parses only Gemini
  weekly and five-hour allowances into the `GOOGLE` result. When any stored
  account in the JSON report has an unstarted Gemini weekly (`7d`) or five-hour
  (`5h`) window (`remaining_fraction >= 1`, or `100%` remaining with no active
  reset description), Clive exports that account's refresh token via
  `agy-auth export --json` into a temporary directory, discovers candidate
  Gemini quota-group models from Cloud Code `:fetchAvailableModels` (preferring
  the lightest listed Gemini model per family and falling back to
  `AGY_TRIGGER_MODELS`), sends a minimal Cloud Code `:generateContent` request
  to start its window timer without switching the active login, verifies via
  `:retrieveUserQuotaSummary` that the Gemini window started (trying the next
  candidate model if a `200` response did not start the window), and re-runs
  `agy-auth usage --all --json` before parsing. Claude/GPT
  allowances from agy are omitted. Remaining percentages become used percentages
  for the ordinary progress bars, snapshots, and trend estimates. The subprocess
  uses `quotas.timeout_seconds`, receives no standard input, and captures JSON
  or tab-separated rows with ISO reset timestamps. Reset timestamps must include
  a UTC offset and are stored in UTC. Missing agy produces an unavailable
  result. Command failures, timeouts, and unrecognized output produce a failed
  result without hiding other providers. The raw command output does not appear
  in the report. Its terminal report groups each provider under a status
  heading. Quota windows use progress bars aligned across all providers, used
  percentages, and compact relative reset times. Both this report and provider
  status order windows from shortest to longest duration, with unknown durations
  last. Equal-duration windows retain the provider's order. Balances and
  unavailable-provider details remain visually secondary. Bars use up to 48
  cells and shrink together to fit the terminal width. Fill still represents the
  percentage of quota used. A cyan diamond marks elapsed time divided by that
  row's window duration. All providers use the same calculation: elapsed time is
  the window duration minus time remaining until reset. The diamond moves from
  left to right as reset approaches. Usage below the diamond is below the
  window's average allowance for elapsed time; usage past it is above that
  average. A solid diamond (`◆`) replaces a filled cell; a hollow diamond (`◇`)
  replaces an unused cell. The diamond's background matches the underlying
  segment: green or red for used quota, and dark grey for unused quota. With
  color enabled, unused cells are spaces with an explicit RGB (30, 30, 30)
  background. The unused diamond uses that same background, not the foreground
  of a shaded block glyph. Without color, unused cells remain shaded block
  glyphs. Positions round to the nearest cell. Due or past resets appear at the
  right edge. Unknown durations, missing or invalid resets, and resets beyond
  the row's window have no marker. Compact reset text remains beside each bar.
  The report has no legend. Diamonds remain visible without color. Color is
  emitted only when enabled and standard output is a terminal. For windows with
  a known fixed duration and a future reset, the report estimates exhaustion
  from the used percentage divided by time elapsed since the earliest active
  window start across the reported resets (earliest future reset minus
  duration), projected across the mean remaining time until reset. It marks
  projected exhaustion before reset, or already exhausted windows, by coloring
  the used fill and percentage red. Other usage stays green. Long exhaustion
  estimates and pace notes do not appear. Zero usage, invalid resets, and
  windows not yet started have no first-check estimate.
  [Quota observations](quota-observations.md) have identities independent of
  their report labels. Each invocation saves successful window usage, collection
  times, and the computed projection ingredients and displayed risk state
  (`used`, `scale`, `used_percent`, `remaining_percent`, `reset`, optional
  `resets`, `at`, `elapsed_fraction`, `remaining_seconds`,
  `window_rate_per_day`, `lookback_rates_per_day`, `rate_per_day`,
  `projected_used_percent`, `exhaustion_seconds`, `at_risk`, and `color`) in
  `$XDG_CACHE_HOME/clive/quota-snapshots.json` (or `~/.cache/clive/` when XDG
  cache home is unset or relative). For a matching provider, window, and reset
  (within 120 seconds of jitter), projections combine rates over
  `quotas.lookback_seconds` (by default 15m, 1h, 6h, and 24h) with the elapsed
  quota-window average when known. Each lookback uses the latest saved sample at
  or before its cutoff; when usage has increased above that sample's value, the
  baseline is anchored to the earliest sample on that contiguous flat usage
  plateau, and duplicate baseline samples count once. Unavailable lookbacks are
  skipped. The median rate determines the estimate, bounded to the minimum and
  maximum rates across intervals of at least 6 hours (including the elapsed
  window average when at least 6 hours have elapsed) so short sub-6h bursts,
  pauses, or integer rounding steps do not override multi-hour or multi-day pace
  when longer lookbacks are absent or deduplicated. Usage decreases of at most
  1% of the window scale are treated as rounding jitter and clamped to zero
  change rather than resetting the active lookback baseline; larger decreases
  within one reset suppress that check's trend and start a fresh active lookback
  baseline at the current sample without deleting earlier saved samples; a
  changed reset starts a new active lookback baseline while retaining prior
  reset cycles on disk. Existing single-sample caches are read as one-element
  histories. Missing or damaged cache data falls back to the window average when
  its duration is known. Cache writes are atomic, and cache access failures do
  not prevent the report from printing. Codex Luna Reserve windows from
  `additional_rate_limits` (`gpt-reserve`) appear separately as `Luna Reserve`,
  with their own used percentages and reset times, in both this report and
  provider status. Accounts without a reserve allowance retain their regular
  windows without a reserve row. Codex and Claude subscription windows use their
  read-only subscription usage endpoints. Z.ai Coding Plan windows and DeepSeek
  balances use their read-only account endpoints. Codex also fetches the
  read-only `/backend-api/wham/rate-limit-reset-credits` endpoint. Both the
  quota report and provider status show the available extra-reset count, the
  applicable count when reported, and every returned grant's title, status, plan
  support, and expiration (UTC date and relative time). Missing expiration dates
  are explicit. A failure fetching or parsing grant details preserves the
  regular usage windows and available summary count, with a separate error line.
  Claude also reads `/api/oauth/usage?cedar_ember=1&skip_spend=1` for manual
  reset grants. Both displays show each grant's remaining and total counts,
  current usability or paused state, and expiration. Eligibility failures show
  the server's reason. An absent grant block says `not reported`, not zero. A
  failed reset lookup preserves the usage windows and adds an error line. These
  reads never redeem a reset. A provider without a dedicated quota integration
  is reported as unavailable; this does not imply that the provider has a
  mutating quota endpoint. One provider's authentication, transport, or response
  failure does not prevent later providers from being checked. Every network
  request is bounded by `[quotas].timeout_seconds` (default 10). The command
  never sends a model request merely to obtain response rate-limit headers.
- The packaged defaults define the complete configuration schema. A config file
  containing an unknown key or changing a value's TOML type is rejected. Array
  element types must also match the packaged default. The `[mcps]` table is the
  exception for names: each child table dynamically names an MCP server and is
  recursively merged by that name across configuration layers.
- Blocking waits are bounded except terminal journal replay, which runs to
  completion because its duration grows with the session transcript. The
  replay cannot be recovered from or skipped: the renderer thread remains busy
  until replay completes, so timing out its caller would only terminate the app.
  The `[timeouts]` table configures session worker startup and shutdown, other
  renderer operations, terminal input polling, escape-sequence collection,
  managed-install lock polling, and log-tail polling. MCP and language-server
  process waits use their existing configured request timeouts. All defaults
  live in `default.toml`.
- `[http].stream_socket_timeout_seconds` is the positive integer socket-wait
  timeout for provider response streams, defaulting to 300 seconds. The same
  configured value reaches Codex, Anthropic API-key and subscription clients,
  and every general-provider protocol through provider construction. Clients
  require the timeout explicitly; provider modules define no competing default.
  It bounds socket connection/read waits, including a pause before the first
  token, and the window in which an HTTP startup retry can begin. It is not
  a total response deadline. `[http].retry_delays_seconds` gives one delay
  per retry; an empty list disables retries. Authentication, model-catalog,
  and MCP timeouts remain separate.
- Each running language server owns one `StreamReaderThread` registered with
  the process `Shutdown`. Its result-release hook publishes the server-stopped
  marker, so however the read ends, a caller waiting for a response is woken
  before the reader completes. Framing the server got wrong ends the read
  without recording a failure, because there is no next message either way.
  Closing a language server terminates its process, closes the response
  stream, and performs the configured bounded worker wait.
- Each `[mcps.NAME]` entry requires `type`, `enabled`, and a positive
  `timeout_seconds`. A local entry has type `local` and requires a non-empty
  string-array `command`; it may have a `cwd` and string-table `environment`.
  A remote entry has type `remote` and requires a string `url`; it may have a
  string-table `headers` and a non-empty string `user_agent`. A remote entry
  may set `bearer_token_file` to a UTF-8 file containing a bearer token. When
  `bearer_token_json_path` is a non-empty string array, Clive parses that file
  as JSON and follows the named object keys to a non-empty string token.
  Credential read and selection failures fail that server without exposing
  file contents. The resulting `Authorization: Bearer TOKEN` header overrides
  a configured literal authorization header.
- Enabled local MCP servers are started in the workspace and communicate using
  newline-delimited JSON-RPC over standard input and output. Their configured
  environment is merged over Clive's environment, and a relative `cwd` is
  resolved from the workspace. Enabled remote servers use MCP Streamable HTTP;
  legacy HTTP+SSE transport is not attempted. Non-loopback cleartext HTTP URLs
  are rejected.
- Clive initializes each enabled server, sends the initialized notification, and
  follows paginated `tools/list` cursors. The model receives only the fixed
  `mcp_help`, `mcp_call`, and `mcp_status` interface, not each remote schema as
  a native tool. The help description contains a short cached index of
  configured server/tool identifiers and brief help. Documentation and
  invocation use exact, separate server and tool identifiers without
  normalization. Disabled and unavailable servers do not prevent built-in tools
  or other MCP servers from operating. See [MCP catalogs](mcp-catalogs.md).
- Startup launches every enabled MCP server on its own `WorkerThread`,
  registered with the process `Shutdown`, and does not wait for connection,
  authentication, initialization, or tool discovery. A server Clive cannot
  reach becomes that server's reported status rather than a worker failure.
  Each connected local server owns one `StreamReaderThread` for its responses
  and one for its diagnostics, registered with the same owner. Closing the
  transport terminates the server's complete process group so descendants
  cannot retain inherited pipe writers, then boundedly joins both readers.
  Shutdown kills the process group immediately and does not spend the server's
  request timeout waiting for graceful termination.
  Clive does not close a buffered stream from another thread while that reader
  may hold the stream's buffer lock.
  A server's tools become available through the fixed interface after discovery;
  discovery never changes the advertised native catalog. Shutdown interrupts a
  startup attempt still in flight instead of waiting for it: the attempt is
  cancelled, a local attempt's process group is killed immediately, and a
  handshake request waiting on that server is woken. An attempt that still
  succeeds after the session closes has its connection immediately closed
  instead of being published into the closed session.
- The model is always offered an `mcp_status` command. It takes no arguments
  and reports every configured server as `disabled`, `connecting`, `connected`,
  or `failed`. Connected entries include their discovered tool count and server
  information; failed entries include the startup error. This command remains
  available while servers start and when no external tools are available.
- `timeout_seconds` bounds startup, protocol requests, OAuth metadata and token
  requests, and the browser callback wait. On shutdown Clive terminates local
  servers immediately. Established remote sessions expire on the server; Clive
  performs no network request during process exit.
- HTTP requests to one ready MCP endpoint run independently and may complete
  out of order. Each owns its request ID, socket, response, deadline, and
  cancellation. HTTP has no shared execution gate or response-dispatch queue;
  a hung request cannot hold up another request to that endpoint. The session
  ID established during initialization is immutable for subsequent requests.
  Stdio requests remain serialized because they share a response stream.
- Each protocol request has a total deadline, including waiting for another
  request on a stdio connection. HTTP body traffic and SSE heartbeats do not
  reset that deadline. Cancellation and deadline expiry interrupt the active
  resource directly: they shut down the HTTP socket or break the local server's
  pipe transport and wake blocked callers. Cancellation does not periodically
  poll a flag. A cancelled stdio waiter does not interrupt the request
  currently owning that connection. Tool expectation deadlines use the same
  cancellation mechanism.
  Abandoning a request stops local waiting; it does not roll back remote side
  effects, and Clive does not automatically replay the request.
  HTTP connections and fully written stdio requests remain usable after local
  cancellation. Interrupting a blocked stdio write kills that server's process
  group because a partial JSON message cannot safely be reused; subsequent
  calls on that transport fail rather than silently restarting the server.
  OS DNS resolution and launching the OAuth browser are not interruptible by
  this mechanism. Connection setup uses the remaining socket timeout; immediate
  socket interruption becomes possible once the socket is published.
- `[mcp.oauth].callback_poll_seconds` sets the standalone browser callback
  polling cap (default 1.0 seconds). Request-bound MCP authorization instead
  waits against the request deadline and interrupts the listener directly.
  `[mcp.oauth].refresh_margin_seconds` sets how early tokens are refreshed
  (default 30.0 seconds): expiry at or before now plus the margin triggers
  refresh when a refresh token exists. Both settings are finite, positive TOML
  floats, shared by all MCP servers, and support user and project overrides.
- Remote requests honor configured headers and the MCP session ID. Configured
  static Authorization headers take precedence over saved MCP OAuth tokens.
  Static authentication rejection reports an error without opening a browser.
  For managed OAuth, a `401` during endpoint initialization starts MCP OAuth:
  Clive follows
  protected-resource and authorization-server
  metadata, dynamically registers a public client, opens an Authorization Code
  with PKCE flow using a temporary loopback callback, and exchanges the code.
  Credentials are stored by server name and exact URL in
  `$XDG_DATA_HOME/clive/mcp-auth.json`, falling back to
  `~/.local/share/clive/mcp-auth.json`, with mode `0600`. Expired access tokens
  are refreshed during endpoint setup when a refresh token is available.
  Authentication completes before tools become available. Ready endpoints use
  an immutable credential snapshot; ordinary tool calls neither refresh tokens
  nor launch browser authorization. Known credential expiry prevents dispatch,
  and an unexpected `401` makes the endpoint unavailable for subsequent calls.
  `/mcp` provides explicit reconnect and browser-login actions; there is no
  automatic reconnect or replay of the rejected tool call. The short startup
  index remains unchanged; invocation rejects unavailable endpoints before
  sending HTTP. A changed URL never receives credentials stored for the old URL.
- Every remote MCP transport, OAuth discovery, registration, and token request
  sends `User-Agent: clive/VERSION (cli)`. A remote server's `user_agent`
  setting overrides this default for that server. For compatibility, a
  case-insensitive `User-Agent` entry in `headers` also overrides the default
  when `user_agent` is absent; `user_agent` takes precedence when both exist.
- MCP text content is returned as tool output. Other content is serialized as
  JSON, and structured content is serialized when ordinary content is empty.
  MCP error results remain visible to the model. Prompts, resources, sampling,
  elicitation, and legacy SSE transport are `PLANNED`.
- An `AiSession` supplies a turn's model, history, and tool client. The same
  session supplies those dependencies for completion, replay, and interactive
  or noninteractive execution; callers cannot pass separate primary clients.
- Clive decodes call arguments at the provider boundary. Foreground and
  background execution use the same captured arguments. Built-in calls invoke
  the local catalog directly; JSON-RPC is used only for actual MCP transport.
- A tool adapter supplies the result's success or failure, model content,
  presentation data, and artifact references separately. Rendering and history
  recording do not infer failure or recover private metadata from output text.
  Tool-result provenance stays with the local producer, outside the result text.
  Remote JSON fields cannot designate local artifacts, filter results, file
  envelopes, expectation rejections, or saved image content. Explicit filters
  and expectation rejections retain their documented model-facing behavior.
  The MCP adapter supplies image content only after validating and saving it.
- Every ordinary built-in and external MCP tool except `ripgrep` and
  `json_query` accepts either `ripgrep_filter` or `json_query_filter`, but never
  both. Clive removes the selected field before calling the tool. The tool's
  complete result is preserved in one command-output artifact and then passed
  as a file to a separate managed ripgrep or jaq process. That process counts
  as a second displayed command and writes a second command-output artifact.
  The filtered artifact is the result evaluated against the caller's expected
  line and byte limits. For structured tool results, the terminal shows file
  references for both artifacts rather than replaying either payload. Genuine
  native command artifacts replay their recorded bytes. Calls without a filter
  retain their existing result behavior.
  If Clive cannot save the filter input, the error includes the complete
  `unfiltered_result` for the model without displaying that body on the
  terminal.
- Failed model tool calls include `tool_error_details`: the tool identifier,
  the exact input schema offered for that request, field-level argument
  problems, and retry guidance. Schema diagnostics are generated locally only
  on failure, without another model request, schema fetch, or tool execution.
  They report missing and unknown fields, types, enum choices, bounds, nested
  array/object locations, and alternative-schema conflicts together. Runtime
  constraints remain the tool's responsibility; an empty problem list does
  not declare a runtime failure safe to retry.
- Error enrichment preserves the original failure and partial operation
  results. Successful calls are unchanged. Failed filesystem batches retain
  successful edits and read baselines; retries must not replay those effects
  blindly. Command-output artifacts and terminal replay remain unchanged.
  Background failures carry the same schema details in their result artifact.
  Details are added after output-limit evaluation so a small output limit
  cannot hide the recovery schema.
- A ripgrep result filter treats no matches as successful empty output. A JSON
  result filter requires the complete tool result to be valid JSON or JSONL.
  Filter subprocesses use their tool's configured timeout and output-byte
  limit. Invalid filters, filter failures, timeouts, and oversized filtered
  results report an explicit error while preserving both artifacts that were
  produced. A safe first stderr line may accompany the error without changing
  either artifact or the model-facing result. A primary tool error is returned
  without invoking a filter, so a filter cannot hide the failure.
- The configuration key `session_root` sets the directory under which Clive
  stores session output. A relative path is relative to the configuration file,
  a path beginning with `~/` is relative to the user's home directory, and an
  absolute path is unchanged.
- When the merged `session_root` is empty, the session root is
  `$XDG_CACHE_HOME/clive`. If `XDG_CACHE_HOME` is unset, empty, or relative,
  Clive uses `~/.cache/clive`. `XDG_RUNTIME_DIR` does not affect session
  storage. Existing sessions remain in their original directories; changing
  the root does not migrate them, and resume searches only the selected root.
- At startup Clive creates a new session directory named
  `{UTC-YYYYMMDDTHHMMZ}_{8-character-id}_session` under the session root. The
  minute-precision UTC prefix sorts lexically in chronological order; the
  random identifier distinguishes sessions created during the same minute.
- Shared random IDs use only the lowercase alphabet
  `abcdefghjkmnprstuvwxyz`, which excludes ambiguous letters and all digits.
  Session directories created by older releases with uppercase IDs remain
  resumable, and resume-code matching is case-insensitive.
- Each session directory contains `conversation.jsonl`, the primary AI's
  journal of provider-shaped conversation items. A secondary AI has the same
  independent record in `conversation.NAME.jsonl`. The Session Records section
  below states the journal's row format and how it replays.
- Compaction resolves the active model's context window from
  `[models.context_windows]` or the shared model catalog's `limit.context`.
  An override uses the quoted `PROVIDER/MODEL` key with a positive integer
  token count. It takes precedence over metadata without a catalog request.
  Missing or invalid context information reports a configuration error rather
  than assuming a model capacity. Model switches and forked clients use their
  own active model's window.
- `[compaction].output_reserve_tokens` and `input_reserve_tokens` each default
  to 16384. Both accept nonnegative integers. The output reserve leaves space
  for generation. If the provider requests a known output maximum, Clive uses
  the larger of that maximum and the configured output reserve. Anthropic
  requests its configured `max_tokens`. Other adapters that omit an output
  maximum use the configured reserve. The input reserve allows growth before
  the next request. These margins do not change provider output limits or
  bound tool results.
  Configure them for the selected models and expected request growth.
- `[compaction].trigger_tokens` defaults to 400000 and caps the automatic
  trigger. The effective trigger is the smaller of that cap and the model
  window minus both reserves. After a provider reports an input size at least
  that large, Clive generates a summary on a background thread while later
  interactions continue against the existing context.
  The primary AI checks this trigger after every provider response and its
  complete tool round. It journals every tool result and durable retention
  record before starting a summary. It does not wait for the entire user
  request to finish. Matched usage, request, and cache metadata are recorded
  for each completed round.
- `[compaction].target_tokens` defaults to 150000 and caps the replacement
  context. Its effective target cannot exceed the model window minus the
  output reserve and twice the input reserve. The extra input reserve leaves
  growth room after compaction. A window that cannot fit those reserves fails
  visibly. For a 131072-token window, default margins and no known output
  maximum, the effective trigger is 98304 tokens and the target is 81920.
  A known 64000-token output maximum lowers them to 50688 and 34304 tokens.
  Clive estimates the fixed system-prompt and tool-schema cost from
  reported usage and measures the startup instructions directly, since they
  are prepended to every request rather than held in the context and a
  compaction cannot remove them. It then retains enough recent wire items for
  the replacement context to start near 75 percent of the target after
  allowing 8000 tokens for the summary.
- Compaction is incremental. One run summarizes only the oldest chunk of the
  context, bounded by `[compaction].max_chunk_tokens`, which defaults to
  120000 and is capped by the effective input budget. The budget measures
  the actual framed text-summary request,
  including serialization and escaping. Chunk boundaries follow user
  messages within the captured snapshot. A summary request is therefore
  about one chunk in size however long the session runs.
- The two rules can disagree, and the user-message boundary wins. A chunk
  ends at the last user message that keeps it within the maximum, so it
  stops short of the maximum rather than overshooting it. Leading summaries
  and retention items stay with the first complete user turn. If that
  combined chunk exceeds the maximum, Clive summarizes it whole rather than
  splitting the turn or summarizing only the prefix. This is the only case
  where a chunk exceeds the maximum. A chunk exactly at the maximum is
  within it. If the whole turn's summary request exceeds the model window
  minus both reserves, Clive reports an error without sending it or
  changing history. It does not split a turn to satisfy the window.
- Each compaction includes the existing summaries in its next summary.
  The installed history therefore has one summary at its head, followed by
  the retained recent history. Compaction does not preserve an accumulating
  summary chain.
- A completed summary is installed before the next primary provider request,
  including requests within a continuing tool loop. The request and current
  instruction report are then rebuilt. A snapshot can include completed tool
  rounds from an active user request. Calls and their results stay together.
  Subagents retain synchronous compaction after each complete response and
  tool round. Interactions appended while a summary was being generated are
  preserved after it. Installing rewrites the journal to the items it keeps,
  replacing the file atomically, so the file
  returns to about the size of the live context at every compaction and stays
  independently loadable on restart. There is no archive file.
- Conversation estimates count encrypted reasoning as one estimated token per
  four encoded characters, rounded up, plus the normal estimate for visible
  fields. This conservative heuristic does not tokenize ciphertext as text
  and does not claim to measure the hidden reasoning. Provider-reported input
  remains authoritative for the automatic trigger.
  Text-summary requests exclude opaque encrypted reasoning and omit reasoning
  items without visible summary or content. They retain visible reasoning
  summaries and other conversation content. Live provider history preserves
  original encrypted items until normal compaction replaces their span.
  The summary-input budget counts this readable request, not the encrypted
  provider-history representation.
- Before installation, Clive reads a fresh journal snapshot and replaces only
  the item IDs covered by the original plan. It preserves current uncovered
  items and uses the fresh boundary for the journal rewrite. This accounts
  for retention edits and interactions that arrived during summarization.
  Clive compares the complete replacement, including the wrapped summary and
  pinned retention items, against that snapshot. If its estimated size does
  not decrease, Clive reports failure without changing the context or journal.
  Successful before/after metrics use the installation snapshot.
- Clive does not start another compaction for an AI while a completed summary
  is waiting to be installed. This keeps one run's chunk boundaries from being
  invalidated by another's between provider requests.
- `main()` owns one `Shutdown` and passes it through session composition.
  Each AI with compaction enabled owns one persistent `InterruptibleThread`
  registered with that owner. Every summary uses a fresh `WorkScope`; closing
  the AI cancels only its active provider request and performs a bounded wait.
  A failed summary leaves the active context and journal unchanged and reports
  a warning before the next provider request. Stopping the worker wakes it
  with a sentinel. A request dequeued after stop is dropped without recording
  a failure.
- A same-provider model switch cancels and closes that AI's compaction worker
  before changing the model. It creates a new worker that derives limits from
  the selected model. An old model's pending summary is not installed after
  the switch. A rejected cross-provider switch leaves compaction unchanged.
- Each session directory contains `ais.json`, which records the configured AI
  names, primary designation, providers, models, and conversation filenames.
- Python logging is written only to `clive.log` in the session directory. It
  is independent of the journal, provider conversation, and terminal output.
  The log records an ISO-style timestamp, severity, process and thread,
  logger, source location, and message. It rotates at 100 MiB, retains up to
  ten rolled files, and compresses each rolled file with zstd as
  `clive.log.N.zst`. The default logging level is `INFO`. Operational events
  cover session setup,
  input routing, provider and HTTP request lifecycles, response usage, tool
  rounds and operations, shell subprocesses, compaction, cancellation, and
  errors. Detailed debug events also cover transcript and conversation writes,
  terminal renderer commands, file operations, tool request IDs and byte
  counts, mode dispatch, language-server processes and protocol requests, and
  managed executable downloads. Request and response payload content is not
  logged. Every outbound HTTP call records its method, destination without
  query parameters or credentials, status or failure class, elapsed time, and
  provider request ID when one is available.
- Each session directory also contains `prefix.log`, a semantic XML transcript
  with a newline after every complete interaction fragment. Presentation that
  depends on the terminal, including edit line-number gutters and colors, is
  produced when the fragment is displayed and is not stored in the log.
- The Session Records section below states what each file must contain and how
  the two relate.
- Each session directory contains bounded undo data under `undo/`. The global
  byte budget defaults to 10 MiB and is configured by `[undo].max_bytes`.
- Undo reads its record once for execution and holds claims on affected output
  artifacts from reverse planning through the writes. It plans all reversed
  sections before writing any file. Repeated sections
  for one path are checked against the preceding planned reverse state, not
  repeatedly against the final on-disk state. A conflict leaves every file
  unchanged and retains the undo entry.
- `!COMMAND` runs `COMMAND` through `zsh`. Its standard output and
  standard error are merged in emitted order, displayed in the terminal as they
  arrive, and appended to `shell.log` in the session directory.
- Commands receive a pseudo-terminal for standard output and standard error,
  so terminal-aware programs apply the user's automatic color and formatting
  settings. Standard input is `/dev/null`, preventing a child from competing
  with Clive's input reader. Clive copies terminal dimensions to the
  pseudo-terminal and updates them while the command runs.
- Commands inherit Clive's complete process environment, including the user's
  `PATH`. The same environment reaches both direct commands and commands run
  through `zsh -c`.
- Commands override environment-selected pagers with noninteractive settings.
  In particular, both `PAGER` and Git's higher-precedence `GIT_PAGER` are `cat`,
  so user configuration cannot insert an interactive pager that waits for input
  Clive deliberately does not give it.
- Clive consumes terminal color and device-attribute queries emitted into the
  isolated pseudo-terminal. They are protocol requests rather than visible
  output, and forwarding unanswered queries later would make the real terminal
  send replies into Clive's input stream.
- Each command starts in its own process group. Completion, timeout, or
  interruption closes the pseudo-terminal and terminates descendants left in
  that group; interruption escalates to `SIGKILL` after a short grace period.
  Clive always waits for the direct child before returning, so it does not
  leave a zombie or a live direct child behind.
- A command a user typed and a command the model asked for record their output
  the same way. Standard output and standard error are merged as the process
  runs, preserving their observable order rather than splitting streams that
  cannot later be recombined exactly. Each command receives a random output ID
  and writes its whole merged output to
  `command_outputs/{output-id}_output.log` in the session directory. Each then
  bounds what enters the terminal, the transcript, and any model request to
  `[tools].max_shell_output_bytes` (default 500000), marking the cut point
  visibly. Bounding never loses output, because the file holds all of it.
- After the command exits, Clive emits an XML `<clive>` message containing a
  file `<ref>` naming the output file, whether or not the output was bounded,
  so the whole output is always reachable. It appends the fragment to
  `prefix.log` and a corresponding developer message to `conversation.jsonl`.
- The transcript records the output itself as a `<command-output>` element
  naming that file, the configured `max-bytes` display budget, and the final
  number of `bytes` that were displayed. Terminal output is bytes rather than
  text: it carries color, cursor motion, and progress rewrites that no XML
  fragment can hold. Referring to the file preserves every byte, so a replay
  reproduces the screen exactly.
- `<command-output>` names a path relative to the directory holding the
  transcript, and a replay resolves it there. An absolute path, or one that
  escapes that directory, is refused and reported in place of the output: a
  transcript can arrive from somebody else, so the paths in it are untrusted
  input rather than locations Clive chose.
- A command a user typed is not bounded in time. The user is present, watching
  it, and owns the interrupt, so only a command the model asked for is subject
  to `[tools].shell_timeout_seconds` (default 120 seconds), unless its `run`
  call supplies `timeout_seconds`. This optional per-call override must be a
  number greater than zero and at most 1200 seconds. Booleans, non-finite
  values, and values outside that range fail before command execution.
  Overrides do not change the configured default or other calls. Timeout
  reporting uses the selected value and preserves partial output. The separate
  `expect.expected_time` cancellation deadline remains active.
- Clive never redraws committed transcript output. It may erase and redraw the
  active editor and queued input rows while output streams above them.
- Interactive input uses curses terminal capabilities in an inline text-entry
  area. It does not enter the alternate screen or draw a separate window.
- The active prompt row has the editor background before the user types. A
  committed empty input becomes a normal unformatted blank line; the new active
  prompt below it has the editor background.
- The editor reapplies its background to each displayed row, including rows
  exposed when multiline input scrolls the normal terminal.
- Shift-Return inserts a newline in the editor. Pasted newlines remain editable
  and never submit individual lines.
- Interactive paste is captured as bytes before keyboard decoding. Bracketed
  paste uses the terminal's start/end markers; payload controls never act as
  editing keys or submit input. Split markers and split UTF-8 sequences are
  accepted, and prefetched trailing input survives the next prompt.
- Without brackets, a burst beginning with printable or non-ASCII input is
  treated as paste after `paste.burst_min_bytes` bytes (default 8), with at most
  `paste.burst_gap_seconds` (0.01) between bytes. Collection ends after
  `paste.burst_idle_seconds` (0.05) without input. This heuristic may classify
  rapid typing as paste or miss slow/short pastes. Escape sequences and repeated
  Return remain ordinary keys; bracketed framing takes precedence.
- Small paste stays inline only when strict UTF-8 decoding succeeds, no Unicode
  control character occurs except tab/CR/LF, and both `paste.inline_max_bytes`
  (4096) and `paste.inline_max_lines` (10) are satisfied. Inline CRLF and CR
  become LF; whitespace is not trimmed. Empty paste changes nothing. Larger
  terminal text becomes a UTF-8 text artifact. Non-UTF-8 terminal input is
  rejected: without native clipboard format information it cannot identify the
  content.
- Ctrl-V invokes native clipboard paste. Interactive `/paste` does the same
  when Return is pressed. Each imported file inserts `[pasted ID_filename.ext]`
  at the cursor, preserving surrounding text and allowing continued typing.
  There is no full path, byte count, or duplicate result notification in the
  editor. For example: `look in [pasted abcdefgh_data.csv] and explain it`.
- The marker is explicit reference syntax, resolved within the session's
  `command_outputs` directory on submission. Traversal and escaping symlinks
  are refused. A missing artifact fails before a provider request. Removing a
  marker removes it from that submission, not from disk. Partial markers remain
  ordinary text. History stores markers unchanged; repeated imports get distinct
  filenames even when the source names or contents match. No paste registry or
  separate artifact lifecycle is introduced.
- `paste.max_bytes` (64 MiB) bounds an accepted payload. Capture keeps bounded
  input buffers, including a final immutable byte copy; it does not stream to
  disk while receiving. Oversized payloads fail without truncation or modifying
  the draft. Framed input drains through its closing marker.
  `paste.receive_timeout_seconds` (30) bounds a capture; an incomplete frame
  quarantines late input until a closing marker or a new bracketed paste
  resynchronizes it. An unframed timeout discards until an idle gap. Shutdown
  interrupts capture polling.
- Terminal paste preserves bytes received from the terminal, not the original
  clipboard representation: terminals may normalize text and generally cannot
  transfer images through bracketed paste. Explicit `/paste` reads the native
  clipboard instead. Ordinary non-paste malformed keyboard UTF-8 still becomes
  replacement characters rather than terminating the editor. The same input
  reader decodes keystrokes and escape sequences when artifact capture is off;
  bracketed paste then inserts text into the draft without creating an artifact.
- Clipboard imports store usable content, not transfer envelopes: text is
  decoded from its declared charset and stored as UTF-8 with a text extension;
  supported image representations become `.png`, `.jpg`, `.gif`, or `.webp`
  files. File selections import snapshots of the selected regular files with
  recognizable names and extensions, not the clipboard's URI/file-list bytes.
  Linux supports URI lists and GNOME copy/cut file lists; importing a cut list
  does not delete its source files. macOS uses native file lists; WSL translates
  Windows file selections using `wslpath`. Directories, remote file URLs, and
  unsupported clipboard representations fail explicitly.
- Generic output artifacts have durable `terminal`, `text`, or `binary` kinds
  and optional MIME types in hidden `.FILENAME.metadata.json` sidecars. The
  producer declares the type; readers do not infer it from file contents. Files
  without metadata have unknown provenance and display as references, not as
  terminal output. Malformed metadata reports an error without displaying the
  payload. Native command producers declare terminal output before writing
  bytes. Metadata is atomically published before content is written, and failed
  grouped imports remove partial files.
  Newly retained structured filter inputs and rejected results are text
  artifacts. Filter and JSON-query subprocess outputs start as binary and
  become text only after strict UTF-8 validation. Reused native command
  artifacts keep their original kind. Metadata sidecars themselves read as
  text unless they have an explicit kind of their own.
  The old run-alias index records paths, not the identity of their current
  contents. An alias alone cannot establish provenance for an untyped file.
  Such artifacts remain intact and accessible by reference; Clive never
  guesses their provenance from their contents.
  Before a managed filesystem edit changes an output artifact, it atomically
  marks that artifact's provenance unknown. A later producer cannot replace
  this marker with a terminal declaration. Filesystem edits cannot directly
  change artifact metadata sidecars. A raw replay checks provenance again
  after capturing bytes and before displaying them.
  Metadata and invalidation files must be single-link regular files. Symlinks,
  hardlinks, directories, and FIFOs cannot establish output provenance.
  Reads fail closed during the brief hardlink-based publication window.
  Output producers and filesystem edits claim a stable per-artifact lock
  before writing. A competing edit fails with a retryable busy error rather
  than overwriting a running producer's output. Lock files remain until their
  session is removed, and the operating system releases claims on exit.
- Text artifacts use strict UTF-8 file reads. Binary reads return kind, MIME,
  path, and size without decoding or replaying the payload. Terminal artifacts
  retain existing byte-exact rendering, including malformed UTF-8. Replay of a
  raw-output reference to a typed non-terminal artifact displays metadata only.
- PTY capture removes the exact `ESC ] 10 ; ? BEL`, `ESC ] 11 ; ? BEL`, and
  `ESC [ c` terminal queries before recording or displaying the stream.
  Preserving those bytes without letting terminal replies enter user input is
  `PLANNED`.
- Submission resolves markers to file references at their positions in the
  message. Text artifacts that satisfy the configured terminal-paste inline
  byte, line, and control-character limits also include escaped content beside
  the reference, within a filename-labeled `pasted_text` element. The editor
  and input history keep the short marker; the submitted conversation and
  prefix journal contain the expanded text. Larger text and binary files stay
  references. Images also become path-backed image content parts. Provider
  adapters encode those files only while building HTTP requests: Responses
  image parts, Chat Completions image URLs, or Anthropic image source blocks.
  Journals retain file references rather than base64 payloads.
  PNG/JPEG/GIF/WebP are supported;
  missing/empty files and unsupported image types fail explicitly. Actual model
  vision support remains a provider/model capability; images are never silently
  discarded. Non-image files remain references for the AI's file tools, even
  when their small text content was included in the submission.
- Noninteractive `/paste` and AI `paste` import the same content and return
  result descriptors without editing a draft or starting a new user turn.
- `/copy --text TEXT` copies literal UTF-8 text; `/copy --file PATH` copies file
  contents, not the pathname. Exactly one is required; empty text is valid.
  `--mime TYPE` selects a format, defaulting to `text/plain`. Relative paths are
  workspace-relative. Unsupported formats fail explicitly. Ctrl-Y remains the
  editor's kill-buffer yank, and terminal selection/copy shortcuts are
  unchanged. The AI tool schema declares both exclusive input alternatives as
  object types, preserving the text-or-path constraint on providers such as xAI.
- AI tools `paste` and `copy` expose these same operations. `paste` takes no
  domain arguments; `copy` accepts exactly one of `text` or `path` and optional
  `mime`. Both require the normal `key` and `expect` metadata. They neither
  modify the active draft nor initiate another user turn. They are unavailable
  to subagents and reject background execution. `clipboard.ai_read` and
  `clipboard.ai_write` independently control their availability (both default
  true); their descriptions require user-requested clipboard access. There is
  no per-call approval dialog or automatic clipboard polling.
- Clipboard adapters use installed native utilities, byte pipes, and no shell.
  Operations serialize within the session and waits use
  `clipboard.timeout_seconds` (5). Missing utilities and unsupported
  environments report errors without losing the session. Native clipboard access
  refers to the process's desktop environment, which over SSH need not be the
  user's local desktop. OSC 52 transport is not implemented.
- Wayland uses `wl-paste`/`wl-copy`; X11 uses `xclip`. These adapters prefer
  file selections, then plain UTF-8 text, then PNG. macOS
  uses JXA/AppKit through `osascript`; WSL uses PowerShell's Windows clipboard.
  Both prefer file selections, then text, otherwise screenshots as PNG (image
  conversion may occur). macOS/WSL copying currently supports plain UTF-8 text
  only and rejects NUL and binary formats. Linux copy utilities retain their
  native clipboard owner after success so clipboard contents survive Clive.
  Failed or timed-out subprocesses have their process groups terminated.
- Capturing a file does not send an unsubmitted draft or start a provider
  request. Only references present at submission reach the addressed AI;
  cancelled drafts leave ordinary output files under session retention.
- Paste command results set `output_display` to `reference`. The generic result
  presentation records ordinary file references instead of raw output, including
  on failures and replay. Expectation checks still measure the complete artifact
  but do not automatically decode or embed its contents in model context.
  Result filters retain reference-only presentation for both original and
  filtered output. Explicit later file reads honor artifact content kinds.
- Result filters include `result_producer = filter` in their model result.
  Locally assigned provenance, not that field alone, identifies a filter result
  for interactive display. Interactive display references filtered structured
  results instead of replaying them as command output. Native command artifacts
  replay their recorded bytes. Primary failures that bypass filtering keep
  their original producer; expectation rejections use the common rejection
  representation. A failed MCP call cannot prove that its artifact fields came
  from a filter, so terminal display reports the error without trusting those
  fields. Model serialization retains the complete filtered result.
  A successful command result may supply a plain `message` for display. Copy
  supplies its byte-count confirmation this way and has no custom presenter.
- Copy tool invocation display shows the text byte count instead of its content,
  including no-color display and replay. Complete arguments remain journaled.
  New command-output files are created exclusively with mode 0600; paste output
  uses the same allocation and retention as every other command-output file.
- Ctrl-J inserts a newline on every supported terminal. Option-Return also
  inserts a newline when the terminal encodes it as Escape followed by Return.
- Plain Return commits the complete editor buffer, colors nonempty committed
  text cyan on the full-width teal input background, and immediately advances
  to a new grey prompt row. Repeated Return presses commit unformatted blank
  lines while keeping the newest prompt grey.
- Enhanced keyboard reporting, bracketed-paste mode, and raw input mode remain
  active for the interactive session so consecutive key presses cannot be lost
  between prompts.
- When raw input mode disables terminal output processing, command-output
  replay temporarily restores the terminal's ordinary LF-to-CRLF output
  processing while writing the unchanged command bytes. The renderer performs
  this write in its serialized command stream, so command output cannot race
  terminal redraws.
- Clive disables application cursor-key mode when editing starts, resumes, and
  stops. This repairs inherited or stale terminal mode without relying on a
  terminal query response racing with user input.
- Clive disables alternate-scroll mode when editing starts, resumes, and stops.
  The scroll wheel therefore scrolls terminal scrollback instead of emitting
  Up and Down keys that navigate input history.
- Newlines and wrapped input scroll the normal terminal window. Model and shell
  output continue immediately below the accepted input.
- Prompt editing remains active while a model response streams. The terminal
  renderer removes the active entry area, writes each output batch, and redraws
  the newest editor state below it.
- Each renderer update uses terminal synchronized-output mode, so erasing and
  repainting the editor is displayed as one frame without intermediate flicker.
- One renderer thread exclusively owns terminal capability calls, cursor state,
  and interactive terminal writes. Input decoding and model processing never
  write to the terminal directly.
- Session execution receives its output destination explicitly. Interactive
  sessions pass their single terminal renderer through command handling,
  response streaming, tool display, error recovery, and waiting-indicator
  operations; they do not replace process-global stdout. Plain and one-shot
  sessions use a borrowed-stream output with no waiting animation or repaint
  capability. Changing global stdout after composition cannot redirect that
  session's output or control messages. Startup and process-exit printing remain
  process-level operations. Headless subagents use their own private sink.
  Command output uses a byte channel in both implementations, never a decoded
  text write. A plain destination without a byte channel reports an error rather
  than decoding command bytes. Output wrappers do not close borrowed streams.
  A renderer without a supplied screen mirror owns a private mirror so raw
  streaming chunks retain cursor continuity without inserting newlines between
  chunks. An explicitly supplied mirror remains shared with screen inspection.
- Renderer dispatch is timed from receipt of an event until the renderer is
  ready to wait for the next event. Dispatch taking more than 5 milliseconds of
  renderer-thread CPU time or 25 milliseconds of wall time is a stall and is
  logged at `CRITICAL` in `clive.log`, with the event name and both durations.
- Return queues a complete input while a response is active and advances to a
  new grey prompt immediately. Queued input rows remain movable until the
  active response completes, allowing later response text to continue above
  them without splitting the response. They enter the transcript in submission
  order.
- Foreground model requests never overlap. Before the next model request,
  Clive collects pending ordinary messages for that AI in submission order,
  including between tool rounds. Each submission remains a separate user
  message; repeated text is not deduplicated. Five messages available at the
  collection boundary enter one request, not five separate tasks. Later
  arrivals wait for the following request boundary.
- Message delivery never cancels an in-flight generation or skips requested
  tools. All calls from the completed response receive their normal results
  before pending messages enter the conversation. Background jobs and existing
  subagents continue unchanged. The AI interprets the new information together
  with the task and results; Clive does not classify intent or force separate
  acknowledgments.
- Built-in commands, shell commands, custom prompt commands, empty input, and
  messages addressed to another AI retain normal outer-loop handling. They
  form ordering barriers: later submissions cannot overtake them. Input
  activity and background-completion notifications do not block delivery;
  completion events remain available to the outer loop and their reminders
  follow the existing provider-request rules.
- If the current response ends the turn, pending input is handled immediately
  by the outer loop, with adjacent messages for the same AI collected for its
  next request. Noninteractive input and one-shot execution are unchanged.
- Collected messages are committed on screen after the completed output and
  journaled as user items before the next request starts. They remain in the
  conversation if that request fails. Input not yet collected stays queued;
  queued input is not a durable inbox. Shutdown and explicit interruption keep
  their existing behavior. Background compaction may overlap a foreground
  request and uses a distinct provider session identity.
- Each user turn snapshots the available tool catalog before its first provider
  request. Every provider request and tool dispatch in that turn uses the same
  immutable definitions and routes. MCP definitions and the brief startup index
  remain fixed across turns, connection changes, and catalog refreshes. Late
  servers are accessible through `mcp_help` and `mcp_call` without adding native
  definitions. Documentation results append to the conversation.
  Interleaved messages do not reset the tool-round budget or refresh this
  catalog snapshot.
- `[tools].max_rounds` is `0` by default, which permits unlimited tool rounds.
  A positive value limits tool rounds to that number.
- A Chat Completions stream must receive its explicit `[DONE]` marker before a
  completed response is recorded. A choice's `finish_reason` does not end the
  stream: trailing usage-only chunks are still consumed. Token-limit and
  tool-call finishes followed by `[DONE]` retain their existing behavior.
  EOF without `[DONE]`, even after a finish reason or usage chunk, raises a
  stream error; partial response text and tool calls are not committed to the
  conversation. Already streamed text remains in the display transcript.
  The SSE reader exposes the marker only to callers that request it;
  Anthropic, Responses, and MCP retain their existing completion policies.
- A failed exchange returns to the prompt instead of ending the session. Any
  ordinary exception at the turn boundary, including HTTP errors, network
  failures, provider-reported failures, authentication failures, and tool
  errors, displays a warning and leaves the prompt active. Process-control
  exceptions still propagate. Text the model streamed before the failure is
  not recorded as a response; already completed tool calls and their results
  remain in the conversation.
- Every dispatched session operation shares a recovery boundary, including
  slash commands, custom-command expansion, user shell commands, and internal
  background/idle events. An ordinary exception reports `operation failed:`
  with its detail, logs the traceback, clears any waiting indicator, and
  proceeds to the next input without recreating the session or its state
  owners. Existing command-specific and AI-turn error messages take precedence
  when those handlers already recover the error. Cancellation or a keyboard
  interrupt during dispatch reports `interrupted` and returns to input.
  `/new`, `/restart`, and process-exit signals still propagate normally.
  Recovery never retries the failed operation or claims to roll back its
  effects. Operations remain responsible for their resource cleanup and state
  invariants; completed history and background jobs remain owned by the same
  session. Startup, input acquisition, shutdown, and an unusable terminal are
  not converted into successful operations by this boundary.
- Tool outputs of 2500 estimated tokens or less are retained without requesting
  a retention decision unless the tool explicitly requires one. Larger outputs
  become Context Triage candidates. Before a later provider request, a hidden
  developer reminder lists each recent unclassified candidate's call ID, tool
  name, and estimated token count. A candidate remains recent while its result
  has at least as many estimated tokens as the history recorded after it. The
  model can keep or summarize listed results alongside ordinary work instead of
  adding a classification-only provider round. Reminders appear in `prefix.log`
  but are not added to conversation history.
- Only nonblank assistant text outside the commentary phase counts as a
  final answer. Unphased text qualifies. Nonverbose one-shot output and
  subagent results use only this text from the terminal response. A subagent
  without a final answer fails rather than returning an earlier update.
  After a completed commentary-only response without calls, Clive requests
  the answer again unless waiting for background work or stopping a goal.
  Two consecutive commentary-only or retention-only rounds without progress
  fail the turn to prevent unlimited retries. An ordinary tool call or the
  first successful retention decision for an ordinary tool result from this
  turn resets the retry limit. Failed decisions, repeated decisions for the
  same result, and decisions about retention outputs do not reset it.
- Retention calls must accompany an ordinary tool call or the turn's complete
  response. When a response contains non-commentary user-visible text and only
  retention calls, Clive records those decisions and ends the turn without
  another provider request. After handling those calls, Clive validates
  structured answers as completed even if the provider reported tool calls.
  A retention-only response without non-commentary
  user-visible text (including commentary-phase updates) still continues so
  intermediate updates or malformed responses cannot prematurely end the turn.
- Every model-requested tool requires an `expect` object containing at least one
  of `expected_lines`, `expected_bytes`, or `expected_time`. Line and byte
  values are nonnegative integers. Time is a nonnegative number of seconds.
  Unknown keys and malformed or empty objects are rejected before execution.
  `expect` bounds the result rather than describing the work, so Clive
  validates it before dispatch and removes it before the tool operation
  receives its arguments. Session controls, builtins, and external tools use
  the same deadline, failure handling, and result evaluation. Session controls
  and clipboard tools remain foreground-only. Job controls and retention
  remain available when the tool-round limit is reached.
- The turn snapshots one tool catalog. Each entry binds the advertised
  schema and tool together. Client composition and subagent restrictions
  consume whole entries. Dispatch selects one entry and calls the tool's
  `from_dict` method before scheduling. A read-only child can execute a
  filesystem batch only if every prepared operation is read-only.
  Each tool declares its workspace access, background eligibility, and
  whether it can run after the tool-round limit.
  A model cannot invoke a tool absent from the catalog. The catalog advertises
  the parallel wrapper without an executable entry. The wrapper expands into
  catalog calls before dispatch.
  Dispatch separates scheduling, working-directory, and result-filter options
  from the operation fields. It validates a supplied `key` as a nonempty
  label. `run` uses the label for output lookup, and symbol rename uses it
  for undo. Tool preparation, execution, and failure reporting leave the
  decoded provider arguments unchanged. Queued work uses the original
  arguments for failure reporting.
  Each `from_dict` method binds the decoded operation values and any call
  resources in the tool's constructor. Filesystem binding captures the
  instruction guard and loads read baselines only for unfiltered foreground
  calls. Instruction discovery and background command display use the
  resulting instance. Foreground and background work call `execute`
  on that instance with cancellation and output resources, not provider
  fields. The executor applies result filters under the same deadline as
  execution. Local directory leases and filter roots follow the prepared
  tool's policy. Local tools return `ToolResult` directly. Remote tools
  decode MCP responses into `ToolResult` at the protocol boundary before
  session result processing.
  The `/copy`, `/paste`, `/session_info`, `/ps`, `/kill`, `/pushd`, `/popd`,
  and `/pwd` commands use the same executor without requiring a model
  `expect` object.
- Expectations are failure limits, not estimates. Each value marks the point
  where the result indicates that the call is wrong and should be revised.
  Prediction accuracy is not the objective.
- The `run` tool requires both `expected_bytes` and `expected_time`. Its byte
  value marks the output volume at which a human would stop and revise the
  command. Its time value similarly marks the unacceptable runtime boundary.
  Omitting either value rejects the call before execution. Other tools retain
  the general one-or-more-dimensions requirement.
- Clive computes an allowed value as `expected + max(expected, tolerance)`.
  Tolerances are 50 lines, 8192 UTF-8 bytes, and 15 seconds. A value rejects the
  result only when it is greater than the allowance; equality is accepted.
  Thus 10 expected lines allow 60, 100 allow 200, and 1000 allow 2000.
- `expected_time` arms cancellation at its allowed value before the tool runs.
  The armed deadline owns one `WorkerThread` registered with the session
  `Shutdown`; nothing waits for it, and shutdown disarms it rather than
  cancelling the call. Disarming waits for a cancellation already in flight,
  so a caller that observes the timeout and then resets its cancellation is
  not cancelled again afterwards. Interruptible tools preserve partial output
  when cancelled. A tool that does not support cancellation may finish, but
  its result is still rejected after it exceeds the time allowance.
- Actual statistics always include complete line count, UTF-8 byte count, and
  monotonic elapsed seconds. When a tool already returned a valid artifact in
  the session's `command_outputs` directory, Clive measures that complete file.
  Otherwise it measures the model-facing output and writes it to a new artifact
  when rejection is required.
  Accepted run results apply the configured model-output byte cap only after
  measuring the complete artifact. Truncation adds an explicit marker without
  shortening or rewriting the artifact.
- Exceeding any configured dimension replaces the model-facing output with one
  `rejected_tool_result` JSON object. It contains all exceeded expectation keys,
  the original expectation object, actual line/byte/time statistics, and the
  relative `command_outputs/NAME_output.log` filename. The complete or partial
  output remains readable there. The replacement remains the call's only
  `function_call_output`; no additional LLM request or conversation is created.
  If the underlying call failed, `execution_failure` inside the rejection
  carries a safe `summary` and the original numeric `exit_code` when present.
  This keeps an execution failure visible to the model without including the
  withheld output. Interactive display also includes the failure summary
  alongside the exceeded limits and output reference.
- A tool invocation failure is recorded as that call's tool output, so every
  function call has an output before the provider receives the next request.
  Clive continues the tool round and lets the model handle the reported error.
  Failed, timed-out, interrupted, and rejected results bypass result filters.
  Background completion reports failure when the returned tool result failed,
  including a nonzero command exit even when no Python exception was raised.
  Filesystem batches preserve an explicit aggregate failure flag through local
  dispatch, result filtering, and expectation evaluation, separately from their
  model-facing Markdown and display metadata. Any operation other than `ok`,
  `unchanged`, `changed`, `applied`, or `reverted` fails the aggregate, as does
  an interrupted batch or a diagnostic-collection error. An empty batch is
  successful. A mixed batch still executes later operations and keeps successful
  edits and undo records; aggregate failure does not imply rollback. Failed
  batches bypass result filters and background completion reports an error.
  Model history and background artifacts retain the complete Markdown, while
  command-output display and replay retain their byte-exact artifact references.
  If a background result's reserved artifact conflicts with a concurrent edit,
  Clive saves the result once to a new text artifact and reports that path.
  A storage failure reports `output_error` without a misleading output-file
  reference. When storage fails, the completed result is not recoverable;
  retaining it in that case is `PLANNED`.
- Before a new turn, Clive repairs a restored or interrupted conversation that
  ends with unanswered function calls by appending failure outputs for those
  calls. Existing conversation items remain unchanged.
- File-tool calls return one Markdown document containing batch execution,
  operation statuses, file content, diffs, diagnostics, and error reasons.
  Reading a managed command-output artifact returns its recorded contents.
  Command-output reads render each model copy before Markdown formatting and
  retain a byte snapshot for raw display and replay. Their model line ranges
  do not slice the replay stream; replay needs the full cursor-control history.
  The same model-facing Markdown is stored in `conversation.jsonl`. For
  ordinary file content, `prefix.log` retains the complete presentation as
  audit-only content beside the compact context summary displayed live and
  during replay. Successful reads do not echo file bodies to the console.
  Edits retain the complete unified diff, including unchanged surrounding
  context, file statuses, and diagnostics. Failures remain visible. The leading
  `fs` heading and execution-mode line are omitted from terminal presentation
  because the call header already states them.
- The model-requested `json_query` tool accepts a non-empty jq-compatible
  `filter` string and a non-empty `path` to a JSON or JSONL file. Relative paths
  resolve from the workspace. It passes the complete filter and path as
  separate jaq arguments, so jq pipes, paths, and shell metacharacters are never
  interpreted by a shell. jaq runs with compact monochrome output and returns
  newline-delimited JSON values on standard output. Standard error, the exit
  status, and the `command` Clive ran are reported separately. The command names
  the executable alone rather than its managed installation path. It is for
  display; Clive never passes it to a shell.
- Clive manages jaq under `$XDG_CACHE_HOME/clive/jaq`. If `XDG_CACHE_HOME` is
  unset, empty, or relative, it uses `~/.cache/clive/jaq`. The
  `[json_query].jaq_version` default is 3.1.1. Downloads use pinned official
  Linux and macOS binaries for x86-64 and ARM64 and reject checksum mismatches.
  Installation is atomic and guarded by the managed-tool file lock.
- A JSON query is bounded by `[json_query].timeout_seconds` (default 30), and
  cancellation interrupts its process group. Timeout escalates to process-group
  termination. Standard output and standard error are each clipped at
  `[json_query].max_output_bytes` (default 10000) for the model. The complete
  output is retained in the session command-output artifact. Installation is
  bounded by `[json_query].install_timeout_seconds` (default 120).
- The model-requested `run` tool accepts a non-empty argument list and executes
  it directly without a shell. It is separate from the batched `fs` file tool.
  When shell syntax is needed, the model requests `zsh` explicitly, as in
  `["zsh", "-c", "COMMAND"]`.
- Every `run` result reports integer `elapsed_ms` wall-clock time measured with
  a monotonic clock. Timing begins before process creation and ends after the
  process exits and its output is captured. Validation errors, spawn failures,
  nonzero exits, timeouts, and interruptions also report `elapsed_ms`. The tool
  description tells the model not to invoke `time` or `/usr/bin/time` solely to
  measure command duration.
- A tool call whose arguments are not a valid JSON object never reaches the
  tool. Clive replaces the arguments in the conversation item with an empty
  object, so every later request can resend the call, and answers the call
  with an error result naming the parse failure and the number of bytes
  discarded. The turn continues rather than failing. The `prefix.log`
  fragment still records the arguments exactly as the model sent them.
- Every ordinary model tool definition except clipboard tools has an optional
  `background` boolean.
  When it is true, Clive removes that field and runs the otherwise unchanged
  invocation in the background. Calls without it, or with it false, retain
  their foreground behavior. `ps`, `kill`, `ack`, and
  `tool_result_retention` cannot be backgrounded.
- An accepted background call immediately returns a lowercase random job ID,
  the invoked
  tool name, `running` status, and its output filename. The original tool call
  owns one `InterruptibleThread` registered with the process `Shutdown` owner.
  The worker uses the original expectation deadline and writes the evaluated
  ordinary tool result to the job output file. While a background `run` call
  is active, PTY output is flushed to that file as chunks arrive, so `ps`
  reports live byte growth. Tools without streaming output remain at zero
  bytes until they return.
- `ps` lists active jobs only, in start order. Each row contains the job ID,
  invoked tool name, elapsed monotonic time, current output-file byte count,
  output filename, and the shell command for a `run` job. Commands longer than
  120 characters are clipped to that bound with a visible `...`; Clive retains
  and executes the complete command. Non-shell tools have no command text. A
  job completing concurrently may disappear immediately after the snapshot.
  An empty active set is a successful empty result.
  Its model-facing description discourages polling: completion notifications
  are automatic, even while idle. Models should yield when only waiting and
  reserve `ps` for explicit status requests, troubleshooting, or cancellation.
- A terminal job is removed from `ps` and retained as a pending completion.
  Before every later provider round, pending completions are supplied in a
  trusted developer reminder containing each job's ID, tool name, terminal
  status, elapsed time, output size, and output filename. Worker threads never
  call a provider, mutate conversation history, or render terminal output.
  Completion instead queues one coalesced internal session event. If Clive is
  idle, the session thread immediately starts a provider round containing the
  trusted reminder and no fabricated user message. If another turn is active,
  the event waits behind it; an event whose jobs were already acknowledged is
  discarded without making a provider request.
- `ack` accepts one or more job IDs. It removes matching pending completion
  reminders without deleting their output files and reports acknowledged and
  unknown IDs. A completion remains in every provider round until acknowledged.
- Model calls to `ps`, `kill`, and `ack` enforce their advertised schemas before
  observing or mutating background work. Invalid arguments return an explicit
  tool error and the model turn remains usable.
  Their required non-empty string `key` is invocation metadata, not a job
  selector. The job-control boundary validates and removes it without
  changing the caller's argument object before validating domain fields.
  Internal calls from slash commands may omit the key; AI calls may not.
- `/ps` invokes the primary AI session's same `ps` tool instance and sends its
  result through the same terminal process-table renderer. The table displays
  every returned job without a whole-result character cap; each command is
  shortened separately by the background-work owner. It does not start a model
  round or maintain a second process snapshot.
- `kill` accepts one exact active job ID or invoked tool name. An ID selects
  that one job. A name selects every active job with that name owned by the
  calling AI session. Jobs owned by another AI session are never selected.
  The result lists selected job IDs in `killed`, or the unmatched selector in
  `unknown`. Selection requests cancellation and returns without waiting for
  workers to exit; each worker later follows the normal completion and
  reminder path.
- `/kill TARGET` invokes the primary AI session's same `kill` tool instance and
  renders its result without starting a model round. `/kill` without a target
  reports its required syntax.
- `/airc TEXT` posts to the session's shared agent channel; `/airc` reads it.
  `/airc /read AFTER` continues from a message ID. `/interrupt @CHILD REASON`
  posts an interrupt command as channel text, interpreted by the child's
  session owner. Interactive channel commands run on the input thread and
  remain available during provider or tool waits. They do not start a primary
  model turn. See [AIRC](airc.md) for mention and interruption semantics.
- Configuration bounds the number of simultaneously active background jobs.
  Reaching the bound rejects a new background start without running its tool.
  Process shutdown interrupts all unfinished background workers and performs
  the normal bounded `WorkerThread` shutdown wait.
- The `fs` `glob` operation returns sorted workspace-relative file paths
  matching an extended glob. Recursive `**` patterns are supported.
  The model-facing Markdown includes those filenames as well as their count.
- File-read paths must be non-empty strings. An invalid operation reports an
  error without discarding later results in the same batch. A read glob selects
  matching files only; matching a directory does not implicitly recurse into it.
- A patch hunk marked `*** End of File` must match the end of the file, ignoring
  the synthetic empty element produced by a final newline. It cannot fall back
  to an earlier occurrence. A context-free EOF insertion appends to the file.
- Clive bundles a pinned static ripgrep executable and uses it as
  the implementation backend for both `ripgrep` and the `fs` `glob` operation.
  Clive invokes the
  executable directly without a shell and verifies the managed artifact during
  installation.
- `ripgrep` uses ripgrep's JSON output and returns normalized path,
  line, column, line text, and submatch ranges. Its pattern uses ripgrep regular
  expression syntax. Result count, output size, and execution time are bounded,
  and the result states whether matches were truncated.
  Ripgrep's base64-encoded non-UTF-8 lines and submatches retain their original
  `bytes` field alongside replacement-decoded display text. Submatch offsets
  and reported columns continue to use the original byte positions.
- The `fs` `glob` operation uses ripgrep file enumeration with null-delimited
  paths
  and glob filters. It returns files, not directories, as sorted
  workspace-relative paths.
- Both operations honor `.gitignore`, `.ignore`, and `.rgignore`, skip
  hidden and ignored paths by default, and do not follow symbolic links by
  default. Inputs allow hidden paths, ignored paths, and symbolic-link traversal
  to be enabled explicitly, and allow include and exclude globs. `ripgrep` also
  accepts a maximum file size; both tools accept a maximum result count.
- Every `ripgrep` and `fs` `glob` result reports the arguments Clive ran as one
  displayable `command` string, so a result can be read against what ran rather
  than only against what was asked for. The executable appears by name alone:
  its managed installation path is identical on every call and states nothing
  about the result. The string is for display; Clive never passes it to a shell.
- A search or glob that matches nothing is an empty successful result, even
  though ripgrep reports no matches as a nonzero exit status. A successful
  result therefore states no exit status, and a failed one states ripgrep's
  exit status and its standard error.
- Every tool call requires a human-readable operation `key` and displays one
  flat line: `key: command key=value ...`. Batched file operations display one
  such line per operation, except a batch containing only reads and globs shows
  one `inspect: read/glob count=N` line. A single read or glob shows its key,
  path, and optional pattern. A single read also shows `start_line`,
  `end_line`, `head`, and `tail` when supplied. Its terminal summary reports
  the actual selected line range. A search shows its key, pattern, and paths.
  These exploratory call previews omit resource limits and other arguments.
  Calls with non-object expectations use the full invocation display so the
  rejected value is identified without printing structured data.
  The complete arguments remain in the transcript. Values use shell quoting
  where needed. For other calls, domain arguments precede resource limits;
  `expected_time` displays as `timeout`.
  Resource limits use very low-contrast styling. `background=true` appears
  last and only when true. Operation keys and commands use a distinctive,
  consistent color profile. Raw argument JSON and tree markers are prohibited.
  MCP domain arguments, including `key`, `expect`, and filter fields, live
  inside `mcp_call.arguments` and are forwarded unchanged. Only the outer
  operation metadata is removed. Common schema augmentation
  preserves existing tool-specific constraints, including run's required byte
  and time expectations.
- Invocation display accepts rejected arguments as well as valid ones, both
  live and during journal replay. Malformed arguments and expectations are
  identified without printing raw structured values. Malformed filesystem
  operation lists use the same safe argument display. Rendering never repairs
  the stored call, executes it, or relaxes execution validation.
- A successful foreground tool result has no status line. Useful human-readable
  output follows the invocation directly; an empty successful result adds
  nothing. Successful ordinary file reads, globs, and searches instead display
  typed context summaries. Read summaries identify the inspected paths and
  selected line ranges, or a whole-file read, and distinguish unchanged rereads
  from changed rereads. Glob summaries identify the pattern and returned file
  count. Search summaries identify the query, search scope, and returned match
  count. Counts accompanied by incomplete or truncated results state that
  limitation. File bodies and search-match text remain available in the complete
  retained result without being echoed to the console. Glob summaries may show a
  few matching paths within the shared context-row budget. A successful
  filesystem batch groups its context summaries into at most three logical rows,
  each clipped after 120 characters. Omitted operations or paths are counted
  explicitly. A truncated-listing count remains visible even when that listing's
  row is omitted. Hidden bodies or details have a `Full context:` reference to
  the result's transcript, resolved to its actual path during recording.
  Successful mixed batches summarize ordinary reads and globs while retaining
  edits and diagnostics outside the context-row budget. An edit or diagnostic
  containing recognized encoded data instead displays an omission and a
  full-context reference. Its complete result remains available. A failed
  filesystem batch shows human-readable error details and successful operations
  before the error without exposing a structured execution envelope. A failed
  file-copy result also identifies the requested path when it can be displayed
  safely, even if the error text's path was omitted. All other tool results
  retain their result-specific presentation. Raw command-output artifacts and
  their terminal controls are never previewed or shortened; their display
  continues through the opaque byte channel. The model receives the complete
  result. When terminal presentation is compact, the journal records the
  complete presentation as audit-only content followed by the displayed summary.
  Replay skips the audit-only fragment and renders that same summary, so a
  compact live read cannot expand into a full file body during replay.
  Interactive expansion controls are `PLANNED`; full detail is accessible
  through the retained result and its explicit reference. An accepted background
  launch likewise adds no status line because its invocation already displays
  `background=true`; `running` is not an error. Exceptional results use the
  operation key once: `key: error: reason`, `key: timeout: reason`, or
  `key: interrupted`. Live display never exposes a structured execution
  envelope. Complete envelopes remain in the journal for replay and diagnostics.
  A nonzero shell exit uses `exit code N` as its reason rather than displaying
  an empty error.
- The shared call formatter owns ordering, quoting, resource styling, and
  background display for built-in and MCP tools. `Invocation` and
  `ResultPresentation` are immutable presentation values: fields cannot be
  rebound or deleted, equality compares fields only between identical types,
  and values are hashable when their fields are hashable. Constructors retain
  positional arguments and defaults. Nested field values are not deep-frozen.
  Tool-specific extraction may
  identify an actual command, such as a shell argv or `grep`, but may not change
  the common grammar. Newly recorded tool calls and results use summaries
  instead of dumping raw JSON, structured arguments, result envelopes, remote
  payloads, encoded blobs, or opaque metadata. This includes unknown,
  malformed, failed, filtered, status, and background results. Tool results
  show human-readable summaries and actionable errors. Successfully retained
  results remain available to the model and in the journal. Hidden detail has
  a full-context reference. `ps` results render as an aligned process table.
  Explicit JSON API output and native command-output bytes are not reformatted.
- Legacy inline tool-result text lacks trusted provenance. Replay and tail
  replace unmarked `<clive>` text with a session-history summary, even when
  the text was an ordinary status or link label. A locally generated compact
  presentation carries `presentation="local"` in the prefix journal, and
  replay and tail render that presentation without legacy suppression. JSONL
  text cannot assert this local marker. Native `<command-output>` references
  in well-formed fragments retain their position and replay recorded bytes
  through the native channel. Reference-only display shows the path instead.
  After a malformed visible fragment, tail can resume at the next line-start
  journal root. A malformed audit-only fragment remains hidden until its
  closing tag; recovering later references after an unclosed audit fragment is
  `PLANNED`.
- Shell tool results use the same `<command-output>` file reference as a
  user-entered command. Live display and replay write the referenced output to
  the terminal directly, preserving its native color and other terminal
  control sequences instead of placing those bytes in XML text.
- The `run`, `read_command_output`, and file-reading `fs` result schemas expose
  `strip_ansi_colors`, which defaults to true. An unbounded terminal emulator
  removes non-rendering controls and applies common cursor movement, erasure,
  insertion, deletion, carriage-return, backspace, and tab behavior to produce
  final plain text only in the result copy sent to the AI. Passing false
  preserves the original sequences for tasks that inspect terminal behavior;
  models otherwise leave the default enabled. Displayed command content always
  uses the unmodified raw artifact; compact ordinary context summaries do not
  replay their underlying file bodies.
- Every recorded command-output artifact is displayed regardless of command
  status or exit code, unless the result declares reference-only presentation.
  Exit status is metadata for the result and may affect a
  separate status line, but it never controls output visibility. This includes
  partial search results accompanied by an error, diagnostics from failed lint
  and test checks, timeout or interruption output, and invocation errors.
  The model-facing result copy likewise includes command output regardless of
  status or exit code, subject only to the caller's expectation limits.
- Command-output bytes are globally opaque on the display path. No producer,
  renderer, logger, inspection path, or replay path may strip, decode, escape,
  normalize, recolor, or pass ANSI and terminal control sequences through XML
  or JSON text rendering. The raw command-output artifact is the sole display
  authority, and every raw output display writes its exact bytes directly
  to the terminal. Reference-only results display metadata, not payload bytes.
  Model-facing tool output is a separate copy and may apply
  the explicitly configured plain-terminal rendering policy above.
- The session composition root owns the absolute command-output directory and
  gives that same path to command writers and file-tool classification. The
  file reader recognizes the whole directory, including unknown filenames and
  mixed batches. Only its model-facing copy is decoded or rendered; display
  and replay reference byte-exact snapshots instead of serializing the bytes.
- Successful ripgrep results display the query, scope, match count, and any
  incomplete or truncated status without echoing individual matches. Empty
  successful searches explicitly report zero matches. Failed searches retain
  their error and partial-result presentation. Match text, locations, and
  structured submatch ranges remain in the complete result sent to the model
  and retained for audit.
- File-tool results are XML-escaped in the transcript and parsed as Markdown
  for live display and replay. Their headings, lists, emphasis, and fenced code
  therefore render instead of exposing Markdown delimiters in the terminal.
- Successful ordinary read bodies remain off-screen regardless of line count.
  The context summary identifies what was read; complete content remains in the
  model conversation and an audit-only transcript fragment. Batched non-read
  results, read failures, and raw command-output reads remain visible under
  their result-specific presentation rules.
- Displayed and replayed tool results name two long fixed roots by sigil: the
  session directory as `$SESSION_PATH` and the managed tool installation root
  as `$CLIVE_TOOLS`. Neither root states anything the reader does not already
  know, and together they can outweigh the result itself. The substitution is
  limited to complete roots and their descendants, not similarly prefixed
  siblings. It applies only to display and replay; the tool result kept
  in the conversation still names the complete path.
- A tool-result retention call displays as one header line naming `retention`
  with its disposition and call ID. Its successful result is not displayed
  separately. Complete arguments and results remain in the conversation and
  transcript.
- The model is offered `read_screen`, which returns all visible terminal text
  cells and non-default ANSI styling when called without bounds or a bounded
  rectangle when given `x`, `y`, `width`, and `height`. Styling is returned as
  positioned runs containing the exact styled text, foreground and background
  colors, and active text attributes. Coordinates address terminal cells from
  the fixed
  bottom-left origin: `x` increases right and `y` increases up. The given cell
  is the region's lower-left cell, width and height are positive cell counts,
  and returned lines remain in visual top-to-bottom order. Clive maintains the
  capture by mirroring bytes its terminal renderer writes; the result states
  that its scope is visible cells written since Clive started, because ordinary
  terminals provide no protocol for reading pre-existing screen contents.
- The model is offered `tty_info`, which reports the current terminal devices,
  dimensions (including pixel dimensions when available), encodings, process
  and foreground process groups, terminal-related environment, numeric termios
  settings, and the screen-capture source and scope.
  Each terminal descriptor includes its own termios and foreground-process-group
  information when available. The screen mirror delays autowrap until the next
  printable character and applies CSI delete-character operations to both text
  cells and their styles.
  Backspace and CSI cursor-left cancel pending autowrap and move from the last
  physical cell, rather than from the virtual position past the right margin.
- File-tool context summaries use operation-specific read and glob metadata;
  they do not select the first lines of the model-facing Markdown. Complete
  edit and failure presentations render their diffs, diagnostics, statuses,
  and reasons with normal Markdown styling.
- Enter submits a non-empty line. Enter on an empty line only advances the
  terminal and does not call the model.
- Every built-in command starts with `/`; the corresponding unprefixed text is
  ordinary model input.
- Typing a command prefix displays matching command names and help text below
  the active editor.
- An unknown single-segment `/COMMAND` is rejected without a provider request.
  Text containing a space or another slash is ordinary model input, so paths
  and prose beginning with `/` remain usable.
- `/help` displays the available commands.
- `/mcp` lists configured MCP servers with their current status and errors.
  The user selects a server, then chooses Reconnect or Browser login.
  Reconnect replaces only that server's connection and rereads any configured
  bearer-token file. Browser login is available only for managed HTTP OAuth,
  not local servers, static credentials, or built-in OpenAI integrations.
  Browser login bypasses saved access and refresh tokens. It preserves saved
  credentials until a new token exchange succeeds. A successful token exchange
  can still be followed by an initialization or catalog failure.
  Replacement interrupts local waiting for that server's in-flight calls,
  including calls from children sharing the service. It never replays calls
  or reverses remote side effects. Other servers remain available.
  Replacement waits for an active documentation refresh before retiring the
  old connection. It also cancels and waits for that server's startup attempt
  before connecting again. These waits are bounded and cancellable. If old
  startup work does not finish within the shutdown timeout, no replacement
  starts. Discovery refreshes the selected server's catalog without changing
  the conversation's fixed tool index. Calls retain the connection whose
  documentation they validated, rather than switching to a replacement.
  Empty menu input cancels selection. Ctrl+C cancels selection or the active
  action and returns to the prompt. Connection and catalog failures remain
  visible in command output and server status. The command sends no
  conversation request to the model.
- `/clear` clears the terminal display without changing the session transcript
  or provider conversation.
- `/goal [--budget N] OBJECTIVE` starts a persistent primary AI goal. See
  [Session goals](goals.md) for controls, continuation and accounting.
- `/compact` blocks while compacting consecutive chunks of the primary AI's
  conversation until its estimated request fits the effective model-aware
  target, capped by `[compaction].target_tokens`.
  Each chunk follows the normal whole-turn and size-reduction rules.
  Fixed prompt and tool overhead is inferred once from the last request and
  its reported usage. Runtime instructions are reserved once. Manual
  compaction does not inflate usage to the automatic trigger.
  Instructions sent outside the item list already contribute to measured
  overhead and are not added a second time. Known runtime size remains a
  minimum reservation when usage estimates are smaller.
  Progress reports the remaining estimated input size and target after each
  installed chunk. The final report gives aggregate item counts and estimated
  conversation tokens before and after the command. A context already within
  the target produces a notice without a summary request or instruction rebase.
  If automatic work is pending, the command waits for and installs that result,
  then continues if needed. Ctrl+C interrupts the active summary request,
  including pending background work, and prevents its installation.
  Cancellation, a later failure, an unattainable fixed overhead, or a summary
  that cannot reduce the context stops the sequence with an error and final
  metrics. Completed reductions remain saved. Instruction state rebases if
  any chunk was installed, even when the command later stops with an error.
- `/doctor` receives its configured provider and model pairs at startup and
  reads current server status from the session's MCP client. It concurrently
  sends a minimal stateless request to every unique configured default, gate,
  and secondary LLM target and sends `tools/list` to every connected MCP server.
  Each probe owns one `WorkerThread` registered with the process `Shutdown`.
  An unreachable target is reported as a check result, not a worker failure.
  Disabled, failed, and timed-out targets are reported independently. A probe
  left running at the deadline is stopped, which cancels the request it is
  blocked in when that probe supports cancellation. Shutdown can still wait
  for that worker within its own timeout. Probes do not enter conversation
  history. The whole diagnostic is bounded by
  `[doctor].timeout_seconds` (default 30).
- `/new` closes the current session and replaces Clive with a fresh process
  using the same arguments except for any resume option. The new process creates
  a new session directory and starts with empty conversations.
- `/login` authenticates the active subscription provider. Codex owns its OAuth
  flow; Anthropic subscription mode runs Anthropic's browser authorization and
  prompts for the code the callback page displays, as
  `spec/providers/anthropic-api.md` specifies. Anthropic API-key mode reports
  that browser login is unavailable.
- xAI is a built-in provider selected with `--model xai/grok-4.7` or
  `/model xai/grok-4.7`. It defaults to subscription authentication and uses
  the xAI catalog for model listing and pricing. Its default Responses endpoint
  supports WebSocket streaming text, reasoning summaries, client tool calls,
  and usage. Explicit `/chat/completions` endpoint overrides retain HTTP Chat
  Completions. Responses continuation inherits the initial instructions, so
  incremental requests omit `instructions` while retaining them for comparison.
  Requests keep `store: false`. Current xAI documentation specifies in-memory
  continuation on the connection with storage disabled.
  `grok-4.7` accepts `minimal`, `low`, `medium`, `high`, and `xhigh`; it
  rejects `none`. `grok-4.3` accepts all six global efforts. `grok-build-0.1`
  rejects reasoning effort, so Clive omits the parameter for that model.
  Model listing does not imply access under a particular subscription.
- `[xai].authentication = "subscription"` uses xAI's device-code OAuth flow for
  `/login`. The browser URL contains the verification code; no loopback callback
  server is needed. Polling honors the server interval and adds five seconds on
  `slow_down`. Denial, expiry, malformed responses, and timeout are errors.
  `[xai.oauth]` configures endpoints, client ID, scope, login and request
  timeouts, minimum polling interval, and proactive refresh margin.
- xAI tokens are atomically stored with mode `0600` in
  `$XDG_DATA_HOME/clive/xai-auth.json` (default
  `~/.local/share/clive/xai-auth.json`). Login, logout, and refresh serialize
  across threads and processes with bounded lock waits. Refresh retains the
  previous refresh token when the response omits a replacement; token expiry
  uses the earlier of `expires_in` and the JWT expiry when both exist. Unknown
  expiry forces refresh on next use. `/logout` deletes only Clive's xAI tokens.
- `[xai].authentication = "api_key"` explicitly selects metered `XAI_API_KEY`
  authentication. Subscription mode never falls back to that key. An existing
  `[providers.xai]` definition retains its configured general-provider behavior
  and takes precedence over the built-in xAI settings; remove or rename it to
  use built-in subscription authentication. xAI subscription quota uses the
  read-only Grok CLI billing endpoint. The request includes the CLI token
  marker `x-xai-token-auth: xai-grok-cli`; without it, xAI omits usage. The
  report shows weekly `creditUsagePercent`, its period end, and each product
  usage percentage present in the response. xAI API-key mode has no
  subscription quota endpoint.
- `/logout` removes credentials for the active subscription provider. Anthropic
  subscription mode deletes Clive's stored Claude tokens; API-key mode cannot
  remove an environment-provided key.
- `[ai].primary_name` names the primary AI backed by the existing top-level
  provider configuration. Each `[[ai.secondary]]` entry has a unique `name`,
  `provider`, and `model`. Clive keeps an `ais.json` registry in the session
  directory and a separate `conversation.NAME.jsonl` for each secondary AI;
  the primary retains `conversation.jsonl`.
- Unprefixed input goes to the primary AI. Input beginning with the exact name
  of a configured AI followed by `:` goes to that AI with the prefix removed.
  A secondary response is preceded by a journaled `NAME:` label. Requests stay
  serialized, and only the primary AI receives tools in this first stage.
- `/status` shows the absolute session path and working directory before
  provider quota lookups. It points to `/session_info` for detailed file
  statistics and compaction history. Each AI entry includes its absolute
  conversation file path. These details
  remain available with quiet startup and do not require a model request.
  `/status` lists every configured AI with its primary designation, provider,
  model, authentication state, and session token totals. It also shows the
  provider's current quota limits, remaining values, and reset times by querying
  the same quota endpoints as `--quotas`. Codex rolling windows show used and
  remaining percentages. If an endpoint lookup fails while response headers
  contain limits, both the latest header limits and lookup failure are shown.
  `LLMClient.provider_limits` delegates to the provider's current snapshot on
  every read, including before any headers arrive. It does not cache headers
  or share quota snapshots between forked clients. Unavailable quota endpoints
  also retain this header fallback; successful endpoint results take precedence.
  Providers without a quota endpoint are reported as unavailable; Clive does
  not estimate an account balance. `/login` and `/logout` continue to operate
  on the primary AI.
- `/restart` accepts an optional `--repaint` flag parsed as a shell-style
  argument with `argparse`. It does not add the command to session records,
  closes the current session resources, restores terminal state, and replaces
  the process with the original command and arguments. The restarted process
  suppresses its startup header once, reopens the same session, and reloads its
  conversation and input history without changing the existing terminal
  display. With `--repaint`, it instead clears the terminal display and
  scrollback and redraws `prefix.log` through the current rendering code.
  Invalid options or quoting report an error and return to the prompt without
  restarting.
- `-r CODE` and `--resume CODE` resume the unique session under the configured
  `session_root` whose eight-letter session ID starts with the given
  case-insensitive prefix. No match or an ambiguous prefix is an argument
  error. Resume restores each AI conversation and input history, suppresses the
  startup header, and redraws the journal through the current rendering code.
- A process holds an advisory lock in `.session.lock` for its entire session,
  including across `/restart`. Resuming a session already locked by another
  process is rejected. Clive never copies a live session because its files may
  be changing and therefore cannot provide a consistent snapshot. Failed
  startup releases the lock so the session can be resumed after the cause
  is fixed.
- Journals, provider clients, language modes, and MCP services register with
  their lifetime owner when they are created. The owner closes its resources
  in reverse acquisition order on normal exit or partial startup failure.
  A cleanup failure does not skip the remaining resources. AI sessions stop
  their background work before the resources they use close. Tool routing
  borrows its clients, so a subagent cannot close its parent's MCP service.
  Owners close before `/restart` or `/new` replaces the process. `/restart`
  passes the still-held lease to the replacement process.
- On a normal interactive exit, Clive prints `Resume with:` followed by a
  shell-quoted copy of its complete current argument vector with any existing
  resume option replaced by `-r` and the session's full eight-letter ID.
- Restart writes input history to a temporary file in the session directory
  and atomically replaces the previous record after closing the file.
- Restart and resume reject a different provider for an existing conversation.
  This applies to the primary AI and existing secondary AIs. Rejection leaves
  conversation files and the saved AI registry intact; primary-provider
  rejection also preserves saved restart input history and releases the session
  lock. Clive never retires or replaces a conversation to change its provider.
  A separate new session can use another provider.
- `!COMMAND` runs a shell command. It retains its shell prefix and is not a
  built-in command. The conversation history records the command text in
  backticks and a
  reference to its output file, so the model can see what ran even when the
  output is empty.
- `/` is reserved for Clive built-in commands. Claude-compatible custom
  commands are invoked as `%NAME [ARGUMENTS]`; Claude built-ins are not
  imported. Clive discovers Markdown commands recursively from managed
  `/etc/claude-code/commands` on Linux or
  `/Library/Application Support/ClaudeCode/commands` on macOS, user
  `~/.claude/commands`, and project `.claude/commands`, with later scopes
  overriding earlier scopes. A relative
  subdirectory remains part of the command name. Frontmatter may provide a
  description. Templates replace `$ARGUMENTS` with the original argument text
  and `$N` with shell-split positional arguments; the highest numbered
  placeholder receives the remaining arguments. Arguments are appended when a
  template has no placeholder.
- Agent Skills are discovered recursively from user `~/.agents/skills` and
  project `.agents/skills`. Claude-compatible managed directories,
  `~/.claude/skills`, and project `.claude/skills` remain fallback sources.
  Each `SKILL.md` requires a frontmatter `name` and may provide a
  `description`. Skills deduplicate by frontmatter `name`, even when their
  directory names or file contents differ. Within each user or project
  scope, `.agents` overrides `.claude` for the same skill name. Skills found
  only in Claude directories remain available. Discovery follows directory
  symlinks and visits each canonical directory once per discovery root to
  prevent cycles. Skill loading reports the canonical directory containing
  `SKILL.md` as the resource base. Listings retain the registration path and
  source, including when a directory or `SKILL.md` is a symlink. The built-in
  `programming-treatise` and `timezones` skills use the packaged
  `clive/programming_treatise.md` and `clive/timezone_skill.md` files without
  requiring user configuration or another checkout. Built-ins have
  lowest precedence; managed, user, then project skills can override the same
  name. Built-in and configured skills are
  advertised through an AI-callable `skill` tool and loaded only when the AI
  selects one. Discovery reads their content, but only names and descriptions
  are advertised; bodies are not included in startup model instructions.
  The `programming-treatise` description presents it as a fallback for
  general programming design when a configured treatise does not cover the
  task, or as a reference when explicitly requested. The `timezones`
  description targets time zone semantics, not date formatting alone.
  A successful skill call sends the complete instructions and resource base
  directly to the model in its tool result. The terminal displays only the
  loaded skill identifier and a link to its source file. Live display and
  replay never echo the instruction body. The audit transcript retains it.
  They are not user commands and are never `%` completions.
- `/skills` lists the session's discovered skills in name order, with each
  skill on one line: a bold cyan identifier, a dim source label, and a brief
  definition. The header points to `/skills -v` for full details. Compact
  entries omit paths and shorten text with an ellipsis to fit terminal width.
  Definitions use the first description sentence, shortened at word boundaries.
  Source labels are `clive-builtin`, `user-agents`, `project-agents`, and
  `claude-compat`. Discovery records the winning source, including for symlinks
  and overrides; rendering does not infer it from the resolved target path.
  `/skills -v` shows separate blocks with the full identifier and source,
  wrapped full description, and dim source path. Paths under the user's home
  directory use `~/`; paths outside it retain their original form.
  Color-disabled output keeps the same layout without terminal styling.
  Both forms use the same resolved skill collection
  supplied to the AI's `skill` tool, including built-ins and scope overrides.
  Listing does not call a model, load a skill body into conversation history,
  or refresh discovery. It also works when AI tools are disabled. An empty
  collection reports that no skills are available. Unsupported arguments
  produce a usage message. `/help` and built-in command completion include
  `/skills`.
- `/exit` exits Clive.
- `/session_info` displays a human-readable snapshot of the current session
  directory, not a raw JSON object.
  The same snapshot is available to every configured AI through the
  `session_info` tool. The snapshot includes the session ID, absolute path,
  snapshot time, start time and elapsed time when encoded by the session name;
  recursive file, directory, and byte totals; every top-level file and its
  exact size and modification time; aggregate statistics for each top-level
  directory; active and registered AI metadata; current conversation item
  counts; token-usage totals; log and rotated-log files; durable compaction
  events; and legacy numbered-conversation archive totals. Files in artifact
  directories such as `command_outputs`, `read_outputs`, and `undo` are counted
  and sized but are not individually listed. A file that disappears or becomes
  unreadable during the snapshot adds a warning instead of failing the command.
- An idle session waits for user input or background completion without
  submitting a timed message to the AI.
- Ctrl-C clears the current input buffer and keeps the editor active. Escape
  cancels the current input line.
- The editor supports the standard Readline-style Emacs editing keys: Ctrl-A,
  Ctrl-B, Ctrl-E, and Ctrl-F move by character or to a line edge; Meta-B and
  Meta-F move by word; Ctrl-P and Ctrl-N navigate history; Ctrl-H, Ctrl-D,
  Ctrl-W, Meta-Backspace, and Meta-D delete characters or words; Ctrl-K and
  Ctrl-U kill to an edge; Ctrl-Y yanks the most recently killed text; Ctrl-T
  transposes characters; Meta-C, Meta-L, and Meta-U change word case; and
  Ctrl-L clears and redraws the screen. Alt-modified keys work with legacy
  Escape-prefixed input, enhanced CSI-u keyboard reporting, and xterm
  `modifyOtherKeys` reporting. Alt-Left and Alt-Right move by word as well.
- Arrow, Home, and End keys accept both CSI sequences and the SS3 sequences
  emitted when a terminal enables application cursor mode.
- Completion is served by an engine holding an ordered list of sources. Each
  source reports the span of the line it completes and the candidates that
  span could become. The first source that offers anything owns the span, so
  a source added later cannot take over text an earlier one already claims.
  A candidate carries the label shown in the menu, the text it inserts, the
  partial text typing more of it would produce, and an optional detail shown
  beside the label.
- Completion sources include built-in commands, configured custom commands,
  model and effort arguments, emoji names, and project files.
- The command source claims the whole line when it starts with `/` and names
  no path or argument, and offers every built-in command that line prefixes,
  each with its description as detail.
- The custom-command source claims a whitespace-free line beginning with `%`
  and offers configured commands, including names containing `/`, with their
  frontmatter descriptions as detail.
- The emoji source claims a `:` typed at the start of a line or after
  whitespace and followed by a letter, together with the name typed after it,
  and offers every emoji name that prefixes. A `:` following any other
  non-space character, as in `12:30`, claims nothing. Names come from the
  Unicode character database, lowercased with spaces and hyphens written as
  underscores, so `:rocket:` names the rocket emoji.
- In prose, an `@` at the start of a whitespace-delimited token offers fuzzy
  matches for paths relative to the working directory. It inserts the full
  `@path`; it does not attach or read file contents. File symlinks are included
  when their targets exist. A filename matching the query exactly or up to its
  extension takes precedence over looser fuzzy matches. Shell and command lines
  do not claim file mentions. A background thread indexes at most
  `[completion].max_entries` Git paths, including untracked but non-ignored
  files. Outside Git it examines at most that many directory entries and
  skips `.git`. Git listing is bounded by
  `[completion].git_timeout_seconds`; when Git is unavailable, the bounded
  directory scan supplies suggestions instead. The index is a per-session
  snapshot; completion refreshes when it becomes ready without waiting for a
  new keystroke.
- While a source claims the span, the editor displays a menu on its own rows
  below the input line: up to eight candidates, each an optional selection
  marker, its label, and its detail, followed by a row counting the
  candidates beyond the eighth when there are any. Each row is clipped to one
  terminal line so the rows below the cursor stay countable.
- Tab completes the claimed span. A span that already names a candidate
  exactly, or that has exactly one candidate, becomes that candidate's text.
  Otherwise the span grows to the longest partial text its candidates share.
  When nothing more is shared, Tab opens a selection on the first row. Tab
  inside a claimed span never inserts a tab character, and a span matching
  nothing leaves the line unchanged.
- A selection exists only after the user opens one. While one is open, Up and
  Down and Tab move it, wrapping at both ends, Return replaces the span with
  the selected candidate, and Escape dismisses the menu and leaves the line
  unchanged. Until then those keys keep their ordinary meanings, so a menu
  that appeared unbidden never takes a keystroke.
- Editing text that changes the claimed span discards any selection and
  revives a dismissed menu, because different text is a different question.
- A source may also finish its span on the key that closes it: typing the
  closing `:` of a complete emoji name replaces `:name:` with its emoji.
- No completion key acts while a paste is in progress.
- Ctrl-R starts an incremental reverse substring search of input history. Text
  already in the editor seeds the query; otherwise the empty query initially
  selects the latest history entry and typing after Ctrl-R builds the query.
  Another Ctrl-R selects the next older match and leaves the oldest selected
  after matches are exhausted. Backspace broadens the query from the latest
  matching entry, and any other editing or submission key accepts the displayed
  match before applying that key. While search is active, the editor displays
  both the query and current match, with the match in the accent color, or
  `[no match]` when none exists.
- Ctrl-Z suspends Clive with normal Unix job control. Before stopping, Clive
  removes its active editor and restores the terminal settings it inherited.
  After `fg` resumes it, Clive re-enters raw input and enhanced-keyboard modes,
  clears the terminal display and scrollback, redraws `prefix.log` through the
  current rendering code, restores the preserved draft below it, and continues
  any work that was in flight.
- While a request, local `!COMMAND`, or model-requested `run` is in
  flight, Ctrl-C and Escape instead abandon it, and the input buffer is left
  untouched. A `KeyboardInterrupt` raised during an in-flight turn or streaming
  response is caught as an interruption. Clive stops displaying an abandoned
  response, reports `interrupted`, and returns to the prompt. An abandoned
  command receives SIGINT as a process group, retains its partial output in the
  normal command records, and returns to the prompt.
- Abandoning takes effect immediately rather than waiting for the model. Clive
  shuts down the request's connection, so the server stops producing the rest
  of the response. This holds at every stage: a request that has been sent but
  has produced no reply at all, one whose reply has begun but whose first token
  has not arrived, and one already streaming are all abandoned at once. A
  request abandoned before it was sent is never sent at all. Only the moment
  spent opening the connection itself cannot be abandoned early.
- A line counts as in flight from the moment it is submitted, so abandoning
  immediately after submitting is honored rather than treated as an idle
  prompt. One further piece of an already-streaming response can still appear,
  because the keypress can land while that piece is being received.
- An abandoned turn keeps the conversation consistent: the request and any
  completed tool results stay recorded, and the abandoned response is not.
  Abandoning during a tool round ends the turn instead of sending the next
  request.
- Ctrl-D exits when the terminal reports end-of-file. If work is in flight,
  Clive first abandons it, including interrupting an active child process
  group, and waits for that work to stop before exiting.

## Session Records

Clive keeps three kinds of session record. They serve different readers and
hold different content:

- `conversation.jsonl` is the primary AI's wire history, and each
  `conversation.NAME.jsonl` is one secondary AI's wire history: a journal of
  the provider-shaped items resent on that AI's later requests.
- `prefix.log` is the semantic XML transcript of the same session, written for
  a person to read and for `clive tail` to render.
- `meta.jsonl` holds response-usage metadata and is never sent to a provider.
  `-vv` tails that metadata to the terminal while the session runs.
- `compactions.jsonl` is the durable, provider-independent history of manual
  and automatic compaction outcomes. Each row records its UTC timestamp, AI,
  trigger, and either the before/after item and estimated-token counts or the
  reported error. Failure to write this diagnostic history is logged and does
  not fail the compaction or interactive session.
- Every completed provider response also records a structured usage event in
  `meta.jsonl`. The event identifies its AI, provider, model, billing mode,
  input tokens, output tokens, cache reads, and cache writes. Tool-call rounds
  are separate events so their usage is not lost.
- `/usage` reports totals for the current session, then rollups by provider and
  model as a syntax-highlighted TOML document. Metered models show an estimated
  USD cost from the configured `models.dev` catalog. Subscription models say
  that cost is included in the subscription. Missing or invalid pricing
  produces `unavailable` rather than failing the interactive session.
  Providers use named tables. Models use arrays of tables with the model ID in
  a `name` field, so IDs containing dots do not become quoted table paths.
- `ais.json` identifies which AI owns each wire-history file; it is registry
  metadata rather than conversation or display history.

### The conversation journal

- A conversation file is a journal of operations, one JSON row per line,
  appended to between compaction installs. Every row carries a random `id`
  assigned once and never reused.
- An item row, `{"id": ID, "item": ITEM}`, adds `ITEM` to the context.
- An edit row, `{"id": ID, "edit": TARGET, "item": ITEM}`, replaces the
  content of the entry the item row `TARGET` added, in place, keeping its
  position and its identity. Edits are local and lossy: the replacement never
  adds information, it substitutes a retention summary for verbatim content.
  Tool-result retention is the only writer of edit rows.
- An edit naming an entry that is no longer in the context is discarded.
  Whatever removed the entry, which in practice is a compaction, already
  removed the verbatim content the edit was written to shrink, so nothing is
  lost by ignoring it. Such a row stays in the journal and means nothing.
- Loading a session replays the journal in order under those two rules. A
  partial final line, which a crash during an append can leave, is discarded.
  A line holding a bare item rather than a row is read as an item, so a
  conversation written before this format still loads.
- Items are never modified once journalled. Threads share them without
  copying, so a change is always a new item under an edit row.
- The store enforces that rather than trusting it. Appending copies the
  row into structures that reject every in-place change at every depth,
  so mutating a journalled row or item raises `TypeError` at the line
  that tried. Code needing a mutable version deep-copies first, which
  yields ordinary dicts and lists.
- Installing a compaction rewrites the file to the rows the compaction keeps,
  through a temporary file replaced atomically. Rows appended while the
  summary was being generated are kept: the row the compaction last read
  separates a row it chose to drop from one that arrived after it looked. A
  crash before the replacement leaves the previous journal intact and the
  compaction simply did not happen.
- The file therefore returns to about the size of the live context at every
  install, and loading a session costs one pass over that bounded file however
  long the session ran.

### Replay

- Replaying `prefix.log` reproduces what the session displayed. Prompt editing
  is excluded, since the editor owns the prompt area and its keystrokes are not
  session content, as are the timings of a display that repaints.
- Replay renders each top-level journal fragment independently. Malformed XML
  in one response therefore degrades only that response, as it did live, and
  does not expose the XML or remove styling from every later journal entry.
- Newlines that separate complete journal records are not display content.
  Entries that display nothing, including empty reasoning and hidden calls,
  produce no terminal bytes or blank rows during replay. Newlines inside
  visible content and raw command-output bytes remain unchanged.
- A replay therefore needs the session directory, not the transcript alone.
  `<command-output>` names a file beside the transcript rather than embedding
  megabytes of terminal bytes in it, so a transcript copied away from its
  directory loses command output.
- Terminal width is a replay input, not a property of the transcript. Content
  whose rendering depends on width, such as a table or a horizontal rule, is
  reproduced at the width of the terminal replaying it.

### Completeness

- Every item appended to any AI conversation file has a corresponding fragment
  in `prefix.log`. Nothing reaches a provider without appearing in the
  transcript.
- A synthetic compaction summary is the sole exception: it replaces transcript
  history already present in `prefix.log` and exists only in the wire context.
  It is not displayed or appended to the human transcript. A retention edit is
  not a second exception, because it replaces the content of an item whose
  fragment is already in the transcript.
- Fragments appear in the order Clive records them. Response and reasoning text
  is written to `prefix.log` as it streams, so a fragment for an item of the
  same response that streamed nothing, such as a reasoning item carrying only
  an encrypted payload, follows the text rather than preceding it.
- Clive appends both records in one operation, so a conversation item cannot be
  recorded without its fragment. Adding a new kind of conversation item
  therefore requires deciding how it displays.
- Containment runs one way only. `prefix.log` also holds fragments that are
  never sent, such as the startup block, so a fragment does not imply an item.

### The fragment for each item

- A user item records `<user>` holding the submitted text.
- An assistant message item records `<response>` holding the escaped
  streamed text; the item keeps the raw text.
- A reasoning item records `<reasoning>`. It holds the provider's summary text
  when one is supplied. Opaque or encrypted reasoning payloads are never
  written to `prefix.log`; the element is empty in that case, recording that an
  item exists and is resent without reproducing bytes no reader can use.
- A tool call item records `<call>` with a `name` attribute, holding the exact
  arguments the model sent. The transcript states what the model asked for,
  separately from what resulted, so a call that fails or is refused is still
  visible.
- A tool result item records the rendered result described above.
- A developer item, such as the one following `!COMMAND`, records the same
  `<clive>` fragment that is displayed.

### Content sent that is not a conversation item

- The system prompt, applicable global and project instruction scopes, explicit
  instruction additions, and tool schemas are sent with every request but are
  not ordinary conversation items. Instruction discovery and precedence are
  defined in `system-prompt.md`; nested scopes are resolved on demand rather
  than by recursively loading unrelated directories.
- The startup `<clive>` block identifies them by content rather than by name
  alone: each instruction file entry carries a digest of the exact bytes sent,
  and the block lists the tool names offered along with a digest of their
  schemas. A digest is the first 12 hexadecimal characters of the SHA-256 of
  those bytes.
- This keeps a transcript accurate after an instruction file changes: the
  digest identifies what was sent, where a path alone would name only where it
  came from.
- Updated instruction reports retain source paths and scopes, compatibility
  caveats, and digests. Discovery failures are visible and block the affected
  model request without terminating the interactive session. When a tool first
  identifies an unseen instruction scope, execution waits for the model to
  receive that guidance and retry rather than writing under unknown rules.

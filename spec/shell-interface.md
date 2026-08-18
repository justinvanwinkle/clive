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
- Clive requires a free-threaded CPython 3.14 build. Starting it on a build
  with the GIL enabled exits immediately with a message naming the requirement
  and how to install such a build.

## Session Behavior

- Running `clive` starts a line-oriented read-evaluate-print loop in the current
  terminal.
- Unless `-q` or `--quiet` is passed, startup prints a compact identity block
  with the Clive version, current provider and model, authentication status,
  and session directory. The title and values use color when color output is
  active; labels stay visually secondary.
- Startup writes a `<clive>` fragment to `prefix.log` listing every startup
  source file that was read: packaged defaults, the user configuration when
  present, the selected system prompt, and the selected repository instruction
  file when present. System-prompt and repository-instruction entries are
  labeled `included in model instructions`, and carry a digest of the bytes
  sent. The fragment also lists the tool names offered to the model with a
  digest of their schemas. This audit fragment is not displayed during startup
  and is not added to provider conversation history. It is audit metadata, so
  restart redraw does not display it.
- Clive records response-usage metadata as JSON message items containing XML in
  `meta.jsonl` inside the session directory. Metadata is never written to
  terminal output, `conversation.jsonl`, or `prefix.log`.
- `clive tail FILE` translates FILE's existing raw XML fragments or JSONL
  message items to ANSI-colored terminal text and follows appended records until
  interrupted.
- Terminal output uses ANSI color when standard output is a terminal,
  `[display].color` is true, and `NO_COLOR` is unset. Redirected output contains
  no color escapes.
- Colored output uses 24-bit RGB escape sequences without 16-color or
  256-color fallbacks.
- `--shitbox` enables a stock-URxvt compatibility output filter. The filter
  converts 24-bit foreground and background colors to the nearest xterm
  256-color palette entry and removes synchronized-output and enhanced-keyboard
  mode sequences that URxvt does not implement. Bracketed paste, ordinary
  curses cursor operations, and Clive's legacy multiline-input keys remain
  active. The filter applies to interactive sessions and `clive tail`.
- A response `<table>` element contains JSON Lines with one object per line.
  Object keys become headers in first-seen order. As each complete line arrives,
  Clive redraws the same client-side ASCII table in place. It wraps cells to the
  terminal width, preserves explicit line breaks, and right-aligns numeric
  columns.
- Model response text is colored so it remains visually distinct from user
  input and shell output. Clive adds no label or typing animation.
- Where a provider streams a summary of the model's reasoning, Clive displays
  it as it arrives, in a secondary color dimmer than response text, so a long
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
- Colored interactive sessions cooperate through
  `$XDG_CACHE_HOME/clive/carpet.sqlite3`, falling back to
  `~/.cache/clive/carpet.sqlite3` when the XDG value is unavailable. Sessions
  join in creation order and contribute their terminal width to one shared
  one-dimensional box without adding another packet. Added cells extend the
  physical domain at the existing cell scale; they do not stretch the existing
  space. Wave evolution therefore scales with the inverse square of the total
  width. Each process independently replays timestamped join, resize, and leave
  events, computes the common state from wall-clock time, and renders only its
  own segment. A join appends empty space; a resize inserts or removes space at
  that segment's right edge; a leave excises that segment and joins the
  surviving sides. Processes heartbeat
  while active and periodically refresh their position, so crashed sessions are
  eventually removed. Any coordination or simulation error silently and
  permanently falls back to the existing single-window carpet for that process.
- `[display].waiting_indicator` turns the strip off. It is display only: it
  never enters `prefix.log`, `conversation.jsonl`, or a replay, because it
  reports on the session rather than belonging to it.
- Response text is Markdown. The stream, `conversation.jsonl`, and
  `prefix.log` keep the raw text; only terminal display formats it. In color
  mode Clive styles these constructs as text arrives: ATX headings, bullet
  lists, ordered lists, task lists, blockquotes, horizontal rules, `**bold**`,
  `*italic*`, `~~strikethrough~~`, `[label](url)` links, backtick inline code,
  and triple-backtick fenced code blocks.
- A fenced code block whose opening fence names a known language is syntax
  highlighted as it streams, each line colored as soon as it arrives.
  Highlighting a line re-reads the block before it, so Clive gathers more lines
  per pass as a block grows. This keeps the cost per line flat and leaves only
  long blocks displaying a bounded number of lines behind. A block whose fence
  names no language, or names one Clive does not know, streams in the flat code
  color instead.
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
  fence marker lines are dropped. Every bullet marker renders as one styled
  `-`, an ordered marker as its number, and a task marker as `[x]` or `[ ]`
  with completion shown in the success color. A blockquote renders a styled
  bar and colors the rest of its line, a horizontal rule fills the terminal
  width, and a link shows its label styled like a `<ref>`, discarding the
  target. Leading indentation is preserved so nested lists stay aligned.
- Markdown styling applies to `<response>` and `<reasoning>` text, including
  text inside `<span>`, and never to `<call>`, `<command-output>`, `<table>`,
  `<diff>`, `<ref>`, or `<clive>` content.
  Line constructs resolve within one line and a fence within one block; no
  construct spans an element boundary. Chunk boundaries in the stream can
  delay display but never change what is displayed. An unpaired marker, an
  emphasis pair enclosing leading or trailing whitespace, and any construct
  still open past an internal length limit render literally, as does all
  other Markdown syntax.
- Model responses and Clive runtime messages are legal XML fragments. In color
  mode, Clive incrementally parses the fragments and renders their text and
  presentation elements. In no-color mode, it displays the original XML
  fragments unchanged and does not parse them.
- Clive runtime messages and warnings use light grey rather than yellow unless
  an explicit `<span>` supplies another color. Command output is exempt: it
  preserves the command's own terminal colors exactly.
- Model output is untrusted, so rendering degrades instead of failing. A
  `<span>` with a missing or invalid color renders with its parent style.
  Invalid `<table>` content (or a table the terminal cannot fit) falls back to
  the raw text the model sent, losing only the table rendering. Any other
  malformed XML switches the remainder of that response to raw passthrough,
  including text buffered for an open table or diff.
- Interactive input has no prompt marker. Every row in the active text-entry
  area has a very dark grey (`#181818`) background.
- Clive loads packaged defaults from `clive/default.toml`, recursively merges
  the user configuration at `$XDG_CONFIG_HOME/clive/clive.toml`, then merges
  the project configuration at `./.clive/.clive.toml`. Later layers override
  earlier layers. When `XDG_CONFIG_HOME` is unset, empty, or relative, Clive
  uses `~/.config/clive/clive.toml`. Missing user and project files are allowed.
- `--config PATH` loads `PATH` instead of the default user configuration. A user
  file can override any default key without repeating sibling keys.
- The packaged defaults define the complete configuration schema. A config file
  containing an unknown key or changing a value's TOML type is rejected. Array
  element types must also match the packaged default. The `[mcps]` table is the
  exception for names: each child table dynamically names an MCP server and is
  recursively merged by that name across configuration layers.
- Each `[mcps.NAME]` entry requires `type`, `enabled`, and a positive
  `timeout_seconds`. A local entry has type `local` and requires a non-empty
  string-array `command`; it may have a `cwd` and string-table `environment`.
  A remote entry has type `remote` and requires a string `url`; it may have a
  string-table `headers` and a non-empty string `user_agent`.
- Enabled local MCP servers are started in the workspace and communicate using
  newline-delimited JSON-RPC over standard input and output. Their configured
  environment is merged over Clive's environment, and a relative `cwd` is
  resolved from the workspace. Enabled remote servers use MCP Streamable HTTP;
  legacy HTTP+SSE transport is not attempted. Non-loopback cleartext HTTP URLs
  are rejected.
- Clive initializes each enabled server, sends the initialized notification,
  follows paginated `tools/list` cursors, and exposes each tool as
  `SERVER_TOOL`. Characters outside ASCII letters, digits, `_`, and `-` become
  `_`. A collision rejects that server rather than silently replacing a tool.
  Disabled and unavailable servers contribute no tools and do not prevent
  built-in tools or other MCP servers from operating.
- Startup launches every enabled MCP server on its own background thread and
  does not wait for connection, authentication, initialization, or tool
  discovery. A server's tools become available atomically after discovery and
  are offered beginning with the next provider request. Shutdown does not wait
  for a startup attempt still bounded by its configured timeout; if that attempt
  later succeeds, its connection is immediately closed instead of being
  published into the closed session.
- The model is always offered an `mcp_status` command. It takes no arguments
  and reports every configured server as `disabled`, `connecting`, `connected`,
  or `failed`. Connected entries include their discovered tool count and server
  information; failed entries include the startup error. This command remains
  available while servers start and when no external tools are available.
- `timeout_seconds` bounds startup, protocol requests, OAuth metadata and token
  requests, and the browser callback wait. On shutdown Clive terminates local
  servers and sends HTTP `DELETE` for established remote sessions.
- Remote requests honor configured headers and the MCP session ID. A `401`
  starts MCP OAuth: Clive follows protected-resource and authorization-server
  metadata, dynamically registers a public client, opens an Authorization Code
  with PKCE flow using a temporary loopback callback, and exchanges the code.
  Credentials are stored by server name and exact URL in
  `$XDG_DATA_HOME/clive/mcp-auth.json`, falling back to
  `~/.local/share/clive/mcp-auth.json`, with mode `0600`. Expired access tokens
  are refreshed before use when a refresh token is available. A changed URL
  never receives credentials stored for the old URL.
- Every remote MCP transport, OAuth discovery, registration, and token request
  sends `User-Agent: clive/VERSION (cli)`. A remote server's `user_agent`
  setting overrides this default for that server. For compatibility, a
  case-insensitive `User-Agent` entry in `headers` also overrides the default
  when `user_agent` is absent; `user_agent` takes precedence when both exist.
- MCP text content is returned as tool output. Other content is serialized as
  JSON, and structured content is serialized when ordinary content is empty.
  MCP error results remain visible to the model. Prompts, resources, sampling,
  elicitation, and legacy SSE transport are `PLANNED`.
- The configuration key `session_root` sets the directory under which Clive
  stores session output. A relative path is relative to the configuration file,
  a path beginning with `~/` is relative to the user's home directory, and an
  absolute path is unchanged.
- When the merged `session_root` is empty, the session root is
  `$XDG_RUNTIME_DIR`. On systems that do not define `XDG_RUNTIME_DIR`, Clive uses
  the operating system's temporary directory.
- At startup Clive creates a new session directory named
  `{UTC-YYYYMMDDTHHMMZ}_{8-character-id}_session` under the session root. The
  minute-precision UTC prefix sorts lexically in chronological order; the
  random identifier distinguishes sessions created during the same minute.
- Random IDs use only the uppercase alphabet `ABCDEFGHJKMNPRSTUVWXYZ`, which
  excludes ambiguous letters and all digits.
- Each session directory contains `conversation.jsonl`, the primary AI's
  current self-contained sequence of provider-shaped conversation items sent
  on later interactions. A secondary AI has the same independent record in
  `conversation.NAME.jsonl`.
- `[compaction].target_tokens` defaults to 100000. After a provider reports an
  input size at least twice that target, Clive snapshots that AI's context and
  generates a summary on a background thread while later interactions continue
  against the existing context. It estimates the fixed system-prompt, startup
  instruction, and tool-schema cost from reported usage, then retains enough
  recent wire items for the replacement context to start near 75 percent of
  the target after allowing 8000 tokens for the summary.
- A completed summary is installed between turns. Interactions appended after
  its snapshot are preserved after the summary and retained tail. The previous
  active wire file is archived as `conversation.0001.jsonl`, incrementing the
  number for later compactions; secondary AI archives retain their name, as in
  `conversation.NAME.0001.jsonl`. The active file is atomically replaced by the
  summary, retained tail, and post-snapshot interactions, so it remains
  independently loadable on restart. `prefix.log` remains one continuous full
  transcript.
- Summary generation is cancelled at shutdown. A failed summary leaves the
  active context and wire file unchanged and reports a warning on the next turn.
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
  logged.
- Each session directory also contains `prefix.log`, a semantic XML transcript
  with a newline after every complete interaction fragment. Presentation that
  depends on the terminal, including edit line-number gutters and colors, is
  produced when the fragment is displayed and is not stored in the log.
- The Session Records section below states what each file must contain and how
  the two relate.
- Each session directory contains bounded undo data under `undo/`. The global
  byte budget defaults to 10 MiB and is configured by `[undo].max_bytes`.
- `!COMMAND` runs `COMMAND` through `zsh`. Its standard output and
  standard error are merged in emitted order, displayed in the terminal as they
  arrive, and appended to `shell.log` in the session directory.
- Commands receive a pseudo-terminal for standard output and standard error,
  so terminal-aware programs apply the user's automatic color and formatting
  settings. Standard input is `/dev/null`, preventing a child from competing
  with Clive's input reader. Clive copies terminal dimensions to the
  pseudo-terminal and updates them while the command runs.
- Commands run with `PAGER=cat`. A configured formatter such as Git's `delta`
  still runs and sees a terminal, but cannot launch an interactive pager that
  would wait for input Clive deliberately does not give it.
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
  `[tools].max_shell_output_bytes` (default 200000), marking the cut point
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
  to `[tools].shell_timeout_seconds`.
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
- Bracketed paste accepts an empty payload and payloads of at least 500,000
  characters without truncation. NUL and other unbound, non-printable control
  characters are ignored rather than entering the text buffer. Malformed or
  incomplete UTF-8 input is replaced with the Unicode replacement character
  instead of terminating the editor.
- Ctrl-J inserts a newline on every supported terminal. Option-Return also
  inserts a newline when the terminal encodes it as Escape followed by Return.
- Plain Return commits the complete editor buffer, leaves its text in place,
  and immediately advances to a new grey prompt row. Repeated Return presses
  therefore commit repeated unformatted blank lines while keeping the newest
  prompt grey.
- Enhanced keyboard reporting, bracketed-paste mode, and raw input mode remain
  active for the interactive session so consecutive key presses cannot be lost
  between prompts.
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
- Return queues a complete input while a response is active and advances to a
  new grey prompt immediately. Queued input rows remain movable until the
  active response completes, allowing later response text to continue above
  them without splitting the response. They enter the transcript in submission
  order.
- Model requests never overlap. A queued input starts only after the preceding
  response and all of its tool rounds complete, so each request includes the
  complete preceding conversation.
- A failed exchange returns to the prompt instead of ending the session. Any
  ordinary exception at the turn boundary, including HTTP errors, network
  failures, provider-reported failures, authentication failures, and tool
  errors, displays a warning and leaves the prompt active. Process-control
  exceptions still propagate. Text the model streamed before the failure is
  not recorded as a response; already completed tool calls and their results
  remain in the conversation.
- Tool calls display their status followed by readable shell output, file
  content, diffs, or error reasons. Successful file mutations are stored in
  `prefix.log` as a `<diff>` element containing only an escaped standard
  unified diff. Interactive display and `clive tail` render each changed file
  with its operation, addition and deletion counts, line-number gutters, and
  colored changed rows. Deleted files display a count instead of their full
  contents. `conversation.jsonl` and later model requests retain the exact
  structured tool result.
- A successful `fs` read is not echoed to the live terminal. The tool call
  already identifies the file being read, while the complete result remains in
  the conversation and transcript. Failed reads remain visible.
- The model-requested `run` tool accepts a non-empty argument list and executes
  it directly without a shell. It is separate from the batched `fs` file tool.
  When shell syntax is needed, the model requests `zsh` explicitly, as in
  `["zsh", "-c", "COMMAND"]`.
- Shell tool results use the same `<command-output>` file reference as a
  user-entered command. Live display and replay write the referenced output to
  the terminal directly, preserving its native color and other terminal
  control sequences instead of placing those bytes in XML text.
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
- A tool result fragment renders every part of the result the model received.
  A diff never suppresses diagnostics, statuses, or failure reasons reported
  beside it in the same result; those follow the diff in the same fragment.
- Diagnostic notification lines use dark grey (`#606060`) text. They remain
  available in the transcript without visually presenting a diagnostic as a
  new Clive warning; operation failures and request errors keep their existing
  warning treatment.
- Enter submits a non-empty line. Enter on an empty line only advances the
  terminal and does not call the model.
- Every built-in command starts with `/`; the corresponding unprefixed text is
  ordinary model input.
- `/help` displays the available commands.
- `/clear` clears the terminal display without changing the session transcript
  or provider conversation.
- `/new` closes the current session and replaces Clive with a fresh process
  using the same arguments except for any resume option. The new process creates
  a new session directory and starts with empty conversations.
- `/login` authenticates the active subscription provider. Codex owns its OAuth
  flow; Anthropic subscription mode delegates to `claude auth login`. Anthropic
  API-key mode reports that browser login is unavailable.
- `/logout` removes credentials for the active subscription provider. Anthropic
  subscription mode delegates to `claude auth logout`; API-key mode cannot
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
- `/status` lists every configured AI with its primary designation, provider,
  model, and authentication state. `/login` and `/logout` continue to operate
  on the primary AI.
- `/restart` discards its input line, closes the current session resources,
  restores terminal state, and replaces the process with the original command
  and arguments. The restarted process suppresses its startup header once,
  reopens the same session, reloads its conversation and input history, clears
  the terminal display and scrollback, and redraws `prefix.log` through the
  current rendering code. This lets rendering changes take effect without
  changing the active conversation.
- `-r CODE` and `--resume CODE` resume the unique session under the configured
  `session_root` whose eight-letter session ID starts with the given
  case-insensitive prefix. No match or an ambiguous prefix is an argument
  error. Resume restores each AI conversation and input history, suppresses the
  startup header, and redraws the journal through the current rendering code.
- A process holds an advisory lock in `.session.lock` for its entire session,
  including across `/restart`. Resuming a session already locked by another
  process is rejected. Clive never copies a live session because its files may
  be changing and therefore cannot provide a consistent snapshot.
- On a normal interactive exit, Clive prints `Resume with:` followed by a
  shell-quoted copy of its complete current argument vector with any existing
  resume option replaced by `-r` and the session's full eight-letter ID.
- Conversation items use the active provider's wire format, so a restart that
  resumes under a different configured provider cannot reuse them. Clive
  retires the recorded conversation to `conversation.<provider>.jsonl`, starts
  a new conversation, and prints a notice naming the provider change. Input
  history is restored either way.
- `!COMMAND` runs a shell command. It retains its shell prefix and is not a
  built-in command.
- `/exit` exits Clive.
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
  untouched. Clive stops displaying an abandoned response, reports
  `interrupted`, and returns to the prompt. An abandoned command receives
  SIGINT as a process group, retains its partial output in the normal command
  records, and returns to the prompt.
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
  `conversation.NAME.jsonl` is one secondary AI's wire history: the exact
  provider-shaped items resent on that AI's later requests.
- `prefix.log` is the semantic XML transcript of the same session, written for
  a person to read and for `clive tail` to render.
- `meta.jsonl` holds response-usage metadata, is written only under `-vv`, and
  is never sent to a provider.
- `ais.json` identifies which AI owns each wire-history file; it is registry
  metadata rather than conversation or display history.

### Replay

- Replaying `prefix.log` reproduces what the session displayed. Prompt editing
  is excluded, since the editor owns the prompt area and its keystrokes are not
  session content, as are the timings of a display that repaints.
- Replay renders each top-level journal fragment independently. Malformed XML
  in one response therefore degrades only that response, as it did live, and
  does not expose the XML or remove styling from every later journal entry.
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
  history already present in `prefix.log` and exists only in the new active wire
  context. It is not displayed or appended to the human transcript.
- Fragments appear in the order Clive records them. Response and reasoning text
  is written to `prefix.log` as it streams, so a fragment for an item of the
  same response that streamed nothing, such as a reasoning item carrying only
  an encrypted payload, follows the text rather than preceding it.
- Clive appends both records in one operation, so a conversation item cannot be
  recorded without its fragment. Adding a new kind of conversation item
  therefore requires deciding how it displays.
- Containment runs one way only. `prefix.log` also holds fragments that are
  never sent, such as the startup block, so a fragment does not imply an item.
- Retiring an AI conversation on a provider change restarts that AI's
  conversation file while `prefix.log` continues. Ordering holds over the
  items appended after the retirement, not across it.

### The fragment for each item

- A user item records `<user>` holding the submitted text.
- An assistant message item records `<response>` holding the raw streamed
  text.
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

- The system prompt, the repository instruction file, and the tool schemas are
  sent with every request but are not conversation items.
- The startup `<clive>` block identifies them by content rather than by name
  alone: each instruction file entry carries a digest of the exact bytes sent,
  and the block lists the tool names offered along with a digest of their
  schemas. A digest is the first 12 hexadecimal characters of the SHA-256 of
  those bytes.
- This keeps a transcript accurate after an instruction file changes: the
  digest identifies what was sent, where a path alone would name only where it
  came from.

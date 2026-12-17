# System Prompt

Status: IMPLEMENTED

- Clive's provider-independent system prompt lives in
  `clive/system_prompt.md`.
- The default prompt directs the assistant to carry the active task across
  follow-ups and compactions, persist through reversible failures and stalled
  approaches without settling for partial work or placeholders, and complete
  any remaining authorized next steps before ending a turn. It forbids
  inventing self-imposed blocking rules, treating local file or skill
  exceptions as automatic approval stops, re-asking for granted permission, or
  carrying earlier refusals across later requests. It requires observed
  evidence for factual claims, post-edit verification, independent judgment
  under challenge, and self-contained final answers that repeat every flaw,
  skipped check, preexisting failure, blocker, or unguided decision rather than
  leaving disclosures only in intermediate commentary. It distinguishes review
  alone from review with fixes and requires stopping for destructive, external,
  or unauthorized actions while clearly identifying blockers and remaining
  work.
- The top-level `system_prompt_file` configuration key selects the prompt file.
- The default prompt path is relative to the packaged `clive` module. A path in
  a user configuration is relative to that configuration file unless it is
  absolute or begins with `~/`.
- Clive loads the prompt once with the rest of configuration and passes it to
  the selected provider adapter.
- The startup stream prints `Reading PATH (N tok) (system prompt)` for the
  selected prompt file. The hidden runtime report labels it
  `included in model instructions`.
- Clive loads all applicable instruction scopes, selecting automatically
  discovered sources independently at each scope. Global guidance precedes
  project guidance. Project scopes run from the nearest Git root through the
  current working directory, inclusive, in broadest-to-narrowest order. A `.git`
  file counts as a root marker, supporting worktrees. Without a Git root,
  discovery checks only the current directory; it does not sweep arbitrary
  ancestors.
- At each project directory, discovery first checks `.agents/rules/*.md`
  (non-hidden immediate `.md` files in sorted filename order). Optional YAML
  frontmatter is stripped; rules with `trigger: always_on` (or no `trigger`)
  are loaded as active guidance, non-`always_on` triggers (`model_decision`,
  `glob`, `manual`) are skipped, and invalid frontmatter or unrecognized
  triggers fail discovery. When `.agents/rules` supplies one or more active
  rules, single-file fallbacks in that directory are suppressed. Otherwise,
  precedence is `AGENTS.override.md`, `AGENTS.md`, then the ordered
  `instruction_fallback_filenames` configuration array. Its defaults are
  `CLAUDE.md`, `GEMINI.md`, and deprecated `CONTEXT.md`. Entries must be plain
  filenames, not paths or glob patterns. An empty array disables compatibility
  fallbacks. Selection is per directory: a root `AGENTS.md` does not suppress a
  child's `CLAUDE.md`, and a child's `AGENTS.md` does not suppress its parent's
  compatibility guidance.
- Global scope first checks `~/.agents/rules/*.md` using the same rule-directory
  semantics; when active rules are present there, single-file global candidates
  are suppressed. Otherwise global scope selects one source: first
  `~/AGENTS.override.md` or `~/AGENTS.md`, then the same pair under Clive's
  configuration directory and then Codex home, then OpenCode's
  configuration-directory `AGENTS.md`, then `~/.claude/CLAUDE.md`.
  Configuration home follows `XDG_CONFIG_HOME` when absolute and nonempty,
  otherwise `~/.config`; Codex home follows `CODEX_HOME` when nonempty,
  otherwise `~/.codex`. `--config` selects the configuration file, not a
  different global instruction directory.
- Selected sources are read as UTF-8 without truncation. Empty preferred files
  suppress fallback; unreadable or invalid UTF-8 sources do not permit silent
  substitution. Startup records discovery errors and retains the resolver so
  the interactive session remains usable. Required discovery is retried before
  a model request, which must not proceed with incomplete instructions.
- Instruction scope is explicit in model-visible reports. More-specific
  instructions override conflicting broader guidance only within their subtree;
  unrelated broader rules continue to apply. Direct user instructions retain
  precedence. The initial instruction snapshot is merged into top-level model
  instructions ahead of tools and messages. That prefix stays byte-identical
  between compactions. Subsequent changes are appended to conversation history
  as developer messages, never substituted into the existing prefix.
- Baseline guidance follows the instruction-source contents. Identical source
  snapshots therefore share a cacheable prefix across sessions while their
  unique baseline identifiers still isolate updates and compaction rebases.
- Compatibility sources are wrapped with their origin and scope. The caveat
  tells the model to apply relevant project guidance, not another agent's
  identity, tools, permissions, configuration, or instruction hierarchy, and
  not to invent equivalents for unavailable capabilities. Original file content
  remains unchanged inside the wrapper.
- Nested scopes are discovered on demand for concrete target files, not by
  recursively reading every instruction file in the repository. At request and
  tool boundaries, discovery checks candidate metadata for visited scopes. The
  shared resolver caches source text, digests, token counts, and compatibility
  wrappers behind a lock. Device, inode, size, nanosecond mtime and ctime, and
  canonical path determine whether a source must be read again. Unchanged
  sources are not reopened or hashed. A source changing during a read fails
  discovery without caching the unstable result. Metadata checks also detect
  selection changes, removals, and symlink retargeting; this is not a filesystem
  transaction. Instructions for a sibling subtree must not apply to an unrelated
  target. New or changed instructions found during tool preflight are supplied
  to the model before the operation executes; the model must retry the operation
  after considering them.
- Each AI owns its discovered target scopes and delivered snapshot; background
  jobs receive an immutable guard against that snapshot. Filesystem operations
  recheck instructions under their execution lock before consuming an operation
  key. A changed source stops the remaining batch; completed operations retain
  their results and undo records. All sections of a single patch, and a single
  undo, use the instruction snapshot checked for that operation. Instruction
  edits take effect for the next operation, not midway through the current one.
  This is not an atomic transaction with external filesystem writers.
- A busy filesystem preflight reports a retryable error instead of waiting on
  another batch's lock. Concrete read-glob matches, patch destinations, saved
  LSP edit targets, and undo targets supply on-demand scopes. Concrete ripgrep
  targets, JSON queries, LSP paths, and explicit command working directories
  also supply scopes. Broad search/listing does not load instructions from
  every possible result subtree; concrete file reads resolve those on demand.
- Each AI preserves exact UTF-8 source bytes in content-addressed `.md` files
  under the session's `instructions/AI/` directory. Child sessions use their own
  `instructions/` directory. An atomically replaced `state.json` stores the
  fixed prefix, delivered versions, baseline identity, and visited scopes so
  resuming a child does not silently rebuild its prefix or repeat delivered
  changes. Source copies are published by atomic replacement, so an interrupted
  write cannot leave a truncated final copy. Snapshots are loaded inside the
  recoverable request boundary.
- Request-boundary changes append one unified diff per changed source at the
  current history tail. Reports identify paths, before/after digests and scopes,
  additions, and removals. Unchanged checks append nothing. Failed discovery or
  journal delivery leaves the previous snapshot intact for recovery. Explicit
  additional instruction files use the same snapshots, checks, and diffs; they
  retain whole-session applicability and remain required files.
- Delivery stages the proposed versions and unique update message in the state
  file before appending to the conversation journal. On reopening, the journal
  determines whether the pending update was delivered. A failed state commit
  after a successful append cannot lose a later reversal or duplicate the
  update. Snapshot state also records the compaction summary row identities. A
  changed generation requires a fresh baseline even if the process stopped
  between installing compacted history and persisting the pending rebase.
- Changing the process working directory clears previously visited target scopes
  and appends the resulting scope changes without replacing the prefix.
  Successful manual or automatic compaction marks the instruction baseline for
  replacement before the next request, loading current versions for all retained
  scopes. Failed compaction keeps the baseline unchanged. The pending
  replacement survives reopening the context. Each baseline identifies its
  updates, so older diffs retained by partial compaction or inherited from
  another AI are historical and do not override the new full snapshot.
  Compaction reserves the instruction prefix as fixed context rather than
  treating it as removable history.
- Shell command text is opaque: Clive does not infer every file a command may
  touch. The model must resolve concrete target-file instructions before shell
  edits, rather than treating a command's working directory as covering all
  possible targets.
- The top-level `instruction_files` configuration key is an array of additional
  UTF-8 instruction files. User and project configuration paths are relative to
  the configuration file unless absolute or beginning with `~/`.
- The default instruction list is empty. The packaged
  `clive/programming_treatise.md` is available as the built-in
  `programming-treatise` skill instead of whole-session startup instructions.
  The packaged `timezones` skill is likewise loaded only through the skill
  tool when relevant to a task.
- Additional instruction files are included alongside the automatically
  discovered instructions. Every configured file is required to
  exist. Canonical source paths are deduplicated, including symlink aliases;
  deduplication preserves scope information. Explicit additions are intentional
  and are not suppressed merely because an AGENTS file exists in their scope.
  An explicitly configured duplicate retains whole-session applicability.
- The startup stream prints one `Reading PATH (N tok) (PURPOSE)` line for every
  startup file. Purposes distinguish default configuration, user overrides,
  project configuration overrides, and the system prompt. Discovered
  instructions show their scopes and whether they are compatibility
  instructions; explicitly configured additions show whole-session
  applicability, including deduplicated sources. Labels describe actual use, not
  the filename. File contents, digests, tool metadata, and runtime-report labels
  stay hidden. The hidden runtime report retains each digest and labels
  instruction files `included in this model report`.
- Token counts estimate the loaded file text using the shared regex estimator,
  not a provider-specific tokenizer. They exclude JSON serialization and
  generated compatibility wrappers; empty files count as zero. Counts are
  captured at load time, so displaying a notice does not reread files. Older
  records without a count retain their count-free display.
- Startup notices show canonical paths. When a file or containing directory is
  a symlink, they add `[symlink via ENTRY]` before the purpose, recording the
  original entry path without intermediate links. Deduplicated instruction files
  retain the first selected entry path. Paths and instruction scopes under the
  current user's home are displayed with `~/` (`~` for home itself); sibling
  directories with similar names are not shortened. These display changes do
  not alter canonical identities, applicability, or model-visible source paths.
- Instruction reports identify selected paths, applicability, precedence,
  compatibility status, and content digests. They preserve the exact sources
  used by a request so subsequent changes do not make the transcript ambiguous.
- Every model request sends the prompt file's unchanged contents through the
  provider's system prompt field. The prompt is not stored as a conversation
  item.
- The default prompt identifies Clive as a software engineering assistant
  running in the user's terminal. It describes Clive's runtime, tools, and
  output format.
- The default prompt describes the runtime report and its precedence:
  repository instructions override the prompt's general guidance, and direct
  user instructions override both.
- The default prompt treats the supplied tool definitions as exhaustive.
- Tool guidance directs independent calls into one response, using native
  multiple calls or `multi_tool_use_parallel` (`multi_tool_use.parallel` is an
  accepted alias). Nested wrappers flatten in order; each leaf gets its own
  call ID and result. Foreground calls remain serial; background tools and
  subagents run concurrently. Result-dependent calls wait for earlier results.
  See [Multicall frontend](multicall.md).
- The default prompt explains that an ordinary tool with a `background` field
  can run concurrently when called with `background: true`, that its immediate
  result identifies the job, and that `ps` lists running jobs. It explains that
  a later trusted reminder reports completed jobs and names their output files,
  and that `ack` dismisses reminders by job ID without deleting output. The
  reminder may arrive in a model round Clive starts when background work
  completes while the interactive session is idle.
  It prohibits completion polling through `ps`, repeated output reads, or
  sleep commands. When no independent work remains, the model yields with a
  brief waiting status rather than claiming completion; Clive resumes it on
  completion. `ps` is reserved for explicit status requests, troubleshooting,
  or selecting work to cancel. Active responses are not interrupted; notices
  arrive at subsequent provider rounds.
  A single job needs no parallel wrapper. Two or more independent background
  `run` jobs go in one `multi_tool_use_parallel` call, as shown by the prompt's
  example. Sequential submission can end after the first job. Independent
  subagent launches use the same wrapper, with one `functions.subagent` entry
  per task and no `background` parameter.
- The default prompt favors direct work. It recommends delegation for
  substantial, self-contained work that can run while the parent makes other
  progress, or for a review that benefits from a fresh perspective. Routine
  discovery, small edits, and tightly coupled work stay in the current session
  to avoid coordination. Delegated work keeps `fork` unless the child should
  work without the parent conversation.
  See [context modes](subagents.md#context-and-cache-seeding).
- `read_command_output` is for `run` aliases, not subagent or skill keys. Other
  tool output uses completion results or `fs` on the supplied artifact.
- The default prompt prohibits raw JSON, machine-structured tool arguments,
  result envelopes, remote payloads, and encoded blobs in interactive terminal
  output. It requires human-readable summaries and actionable errors for all
  tools, including unknown, malformed, failed, filtered, status, background,
  and replayed results. Complete results remain in model context and the
  journal. Native command output and explicitly requested JSON responses keep
  their existing contracts.
- The default prompt prohibits YAML presentation. It directs commands to
  terminal command form and prefers TOML for authored structured presentation.
  JSON remains valid for required protocol and tool arguments.
- The default prompt directs workspace reads, globs, and patches to `fs` and
  execution to `run`. `fs` patches use unique context. Exact rereads may
  return an unchanged status or a diff.
- The default prompt directs JSON inspection and transformation to
  `json_query`, with a JSON or JSONL file in `path` and the complete
  jq-compatible pipeline in `filter`, instead of inline JSON, shell pipelines,
  or ad hoc Python.
- The default prompt directs the model to prefer the most specific available
  tool and not use `run` to read, list, search, filter, or query workspace data
  when a dedicated tool supports the operation.
- Tool resource expectations are failure limits, not predictions.
- Tool results larger than the configured retention threshold become Context
  Triage candidates. A structured tool result may explicitly become a
  candidate below that threshold, which selection reads use for their Markdown
  artifacts. The prompt directs the model to return retention calls with an
  ordinary tool call or the complete final response, and never in a response
  containing only retention calls.
  Needed source, constraints, diagnostics, and failures may be kept; bulky or
  repetitive material may be summarized with a durable replacement. Unclassified
  results remain intact.
- The default prompt keeps ordinary `run` calls on the configured timeout
  (120 seconds by default). It discourages longer `timeout_seconds` overrides
  except for a clear need, such as waiting for CI, and states the 1200-second
  override cap. Long waits run in the background and must also set a suitable
  `expect.expected_time`, whose deadline remains independent.
- The default prompt identifies XML `<user>` elements as user input and
  `<clive>` elements as trusted runtime context generated by Clive rather
  than user-authored text. It notes that a `<clive>` message may reference an
  output file by `<ref>` which the model reads through `fs` when needed.
- The default prompt documents the basic session-directory layout and the
  purpose of conversation records, the semantic transcript, AI metadata,
  diagnostic and usage logs, shell and command outputs, selection-read
  artifacts, and undo data. It directs the model to read referenced session
  files when they contain evidence needed for the task.
- The default prompt requires each model response to be plain Markdown,
  including any text sent alongside tool calls (a tool-calling turn may instead
  send no text). The model emits no wrapper element, no presentation elements,
  no XML entity escaping, and no ANSI escapes; shell redirects, heredocs,
  generics, and HTML are written exactly as they would appear in a file. Clive
  escapes model text at the provider boundary and writes the `<response>`
  wrapper into the transcript itself. `<clive>` remains reserved for runtime
  messages Clive writes, and text inside fenced code is shown exactly as
  written.
- The default prompt lists the Markdown constructs Clive renders in response
  text (ATX headings, bullet, ordered and task lists, blockquotes, horizontal
  rules, bold, italic, strikethrough, links, inline code, fenced code blocks,
  and pipe tables), states that other Markdown syntax renders literally, and
  requires every opening fence to name its language so the block is syntax
  highlighted.
- The default prompt defines tables as GFM pipe tables with a header row and a
  delimiter row, whose cells hold plain text without pipes or newlines.
- The default prompt directs file references to `path` or `path:line` form,
  which Clive links when the path exists, and URL references to bare URLs or
  `[label](url)` links. It notes that a link displays its label as a terminal
  hyperlink, so a label must stand alone.
- The default prompt does not ask the model for `<span>` colors or `<ref>`
  elements. Those elements remain valid in journals because Clive authors
  them in tool-result fragments.
- Command output is kept separate from authored response formatting. The prompt
  requires storing and replaying opaque output bytes through the raw artifact
  channel without stripping, decoding, escaping, normalizing, recoloring, or
  routing terminal controls through XML or JSON text rendering.

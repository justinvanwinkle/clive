# Subagents

Status: IMPLEMENTED

## Invocation and ownership

- The primary AI receives `subagent` when tools and `[subagents].enabled` are
  enabled. `task` is required; `model`, `access`, `context`, and `agent_id` are
  optional. `model`, `access`, and `context` apply only to a new child. A normal
  tool invocation carries a non-empty `key`.
- Accepted launches add no serialized result envelope to the terminal.
  Launch failures display the operation key and a readable error. Complete
  arguments and results remain in the conversation and transcript.
- Calls launch background work immediately, returning the job ID and result
  artifact path. Existing `ps`, `kill`, `ack` and completion notifications
  apply. Independent launches should be submitted together through the
  [multicall frontend](multicall.md) or multiple native calls in one response.
  Subagent parameters omit `background`; the tool already returns immediately.
  Tool guidance directs the parent to completion notices for job status and
  `airc` for shared chat. Result artifacts need reading only for missing
  task-relevant evidence; acknowledging completion requires no redundant read.
- The default is the parent's model and reasoning effort at the originating
  request, not startup defaults. `model` accepts a model ID within the parent's
  provider or PROVIDER/MODEL for any configured provider, including named
  general providers. Everything after the first slash is the model ID.
  The tool's model parameter description lists configured provider names.
  An omitted model preserves the parent's exact ID, including slashes.
  Unknown providers and empty target components fail before launching work.
  Cross-provider children use the target provider's configured reasoning
  effort rather than attempting to translate the parent's setting.
- Each child owns its model client, conversation, built-in tools, tool aliases,
  undo state, transcript and cancellation. MCP connections remain owned by the
  root session and are borrowed through an immutable catalog snapshot. Closing
  a child never closes those connections. Children use the same workspace;
  this is not a worktree or an operating-system sandbox. Edits require disjoint
  task ownership. Recursive delegation and child background tools are denied.
- The active-child limit is `[subagents].max_active`, defaulting to 64.
  Excess launches fail
  before execution rather than queueing unbounded work. The shared background
  job limit applies as well. Killing an admitted child before its model work
  starts reports an interrupted turn and releases its active slot without
  entering the model runner.

## Follow-up turns

Children also participate in the shared [AIRC channel](airc.md). Mentions are
delivered at model-request boundaries. `ChildSession` interprets channel text
`/interrupt @ID REASON` to cancel and continue an active attempt within the same
assignment, without extending its deadline or tool-round budget.

- `subagent` accepts `agent_id` with a new `task` to continue a successfully
  finished child owned by the same parent in the live session. Unknown IDs,
  running children, and failed or interrupted children are rejected without
  launching replacement work. Resumption after restarting Clive is PLANNED.
- Launch and completion results include the stable `agent_id` and one-based
  `turn`. Each turn has its own background job `id`, result artifact, and
  completion notification. Use the job ID for `kill` and `ack`; acknowledging
  a result does not remove the child's resumable context.
- Follow-ups retain the child's conversation, provider, model, access, tool
  catalog, and tool-local state. They do not copy the parent's newer context.
  Supplying `model`, `access`, or `context` with `agent_id` is rejected; start a
  new child instead to change those choices.
- Only one turn may run per child. Every turn gets fresh cancellation and
  timeout/round budgets and counts against the existing active-work limits.
  Rejected submissions do not append a task or consume a turn number.
- Resume validates the child's current directory before starting work. If that
  directory was removed, the tool reports its path and preserves the child's
  successful status, turn number, and saved state. Directory history does not
  prevent removal while the child is idle.
- Child clients and tools remain owned by the child between successful turns
  and are closed when the parent closes. A failed or interrupted turn releases
  those resources and cannot be resumed in this increment. Shared MCP
  connections remain root-owned.
- The child journal and transcript append across turns. Final-response lookup
  is restricted to the current turn; an earlier answer cannot mask a follow-up
  that ends without an answer. Metadata describes the latest turn, while each
  earlier background result remains unchanged.

## Context and cache seeding

- `context` selects the child's initial context. `fork`, the default,
  detaches the parent's exact input items. `startup` starts with the normal
  startup-files message and no parent history. `empty` starts with no history,
  startup files, instructions, system prompt, or skills. The assignment is
  then appended. Resume keeps the selected context and cannot override it.
- A fork detaches the exact input items after runtime/triage/background
  reminders are assembled. The fork precedes the response containing the
  delegation call, so it inherits no unresolved calls from that response.
- Parent retention and compaction cannot mutate a held fork. The child appends
  its assignment and execution restrictions instead of replacing system
  instructions. The child advertises its own available tool catalog, not the
  parent's job controls. Tool authority is also enforced in dispatch.
- Same-provider history remains unchanged in detached copies.
  Cross-provider history preserves message roles, text, refusals, tool calls,
  arguments, results and ordering in the shared text/tool representation.
  Vendor metadata and opaque encrypted reasoning are excluded; public reasoning
  summaries and reasoning text become explicitly labeled assistant text.
  Empty text blocks are omitted. Unsupported visible content, including
  multimodal content, fails explicitly rather than silently losing evidence.
  Tool IDs are remapped by occurrence to portable identifiers with matching
  results. Sequential reuse is supported; overlapping duplicate IDs and
  incomplete pairs fail. Historical text mentioning old IDs is not rewritten.
- Cross-provider forks do not automatically summarize or truncate inherited
  history to fit a smaller model. A target context-window rejection is reported
  as a child error without altering the parent's history.
- The appended assignment is a developer message that identifies the child
  role and treats earlier requests as reference context, not fresh work.
- Provider client factories preserve the original system instructions and
  construct independent transports. Each child gets its own provider cache
  identity: the root session's `prompt_cache_key` and HTTP session-id header
  suffixed with the child's agent ID. Sibling children and the parent never
  share a routing slot, so their divergent continuations cannot displace one
  another's cached prefixes.
- Same-provider, same-model children begin immediately. For each different
  provider/model and tool catalog within an originating request snapshot,
  one child's first real response is the seed.
  Siblings wait until that complete response returns; a first text delta is not
  sufficient. No duplicate, discarded warm-up request is generated.
- A failed or cancelled seed fails its waiting cohort instead of allowing a
  cold-request stampede. A later parent request creates a new cohort. Different
  targets and tool catalogs have independent gates. Waits are bounded by
  `seed_wait_seconds` and poll cancellation at `seed_poll_seconds`.
- Seeding prevents simultaneous cold starts for a cohort; it does not inspect
  provider cache residency or wait for a nonzero cached-token count.
- Children use normal retention tools and compact their own conversation
  after completed model responses when the configured threshold is reached.
  Compaction completes before the next model request, including within a
  tool-heavy assignment. Tool rounds are unlimited by default; a positive
  `max_tool_rounds` configures a per-assignment limit.

## Access

- `workspace` is the default. It permits the full ordinary built-in toolset,
  skills, terminal inspection and configured MCP tools. Built-ins retain
  child-local state and artifacts; terminal inspection observes the root
  session's synchronized screen. This is not a sandbox or new credentials.
- Workspace children borrow the root's fixed MCP interface immediately without
  waiting for discovery. `mcp_help` and `mcp_call` wait only when their selected
  server is needed, subject to catalog and tool deadlines and cancellation.
  Failed or disabled servers remain visible through `mcp_status` without
  preventing other tools from operating. Children share the root's catalog
  cache and refresh flights while retaining independent invocation metadata.
- Explicit `read_only` permits `fs` read/glob/diagnostics, `ripgrep`,
  `json_query`, and `read_command_output`. Mixed filesystem batches containing
  an edit are rejected before any operation is dispatched. Shell commands and
  external tools are denied. File reads are not restricted to the workspace.
  Read-only children do not borrow configured external MCP tools or wait for
  their discovery.
  Read-only children keep `airc`, which the session adds outside this filter,
  so they can ask questions and report progress on the shared channel.
- Child session information and retention operate on child state. Parent job
  controls and recursive delegation are not available inside a child.
- Child catalogs exclude `subagent`, `ps`, `kill`, `ack` and the common
  `background` option. Attempts to launch child background tools or second-level
  subagents are rejected before execution, even if a model requests them.

## Lifetime and persistence

- `timeout_seconds` sets the cancellation deadline for the whole job, including
  seeding and tool work.
  Cancellation interrupts provider I/O and cancellable shell/tool work. Shared
  MCP calls retain the transport's configured request timeout; cancellation
  does not close a shared connection or interrupt another agent's request.
- Root session shutdown cancels active children before closing usage streams.
  Normal child errors become result artifacts and do not terminate the prompt.
- One-shot `-p` sessions wait for background work and deliver each completion
  once before exiting, allowing the parent to read child reports and respond.
- `agents/ID/conversation.jsonl` is a self-contained child journal, including
  inherited input. `prefix.log` records the child's new interactions.
- `agent.json` records task, parent AI, model, access, status and result path.
  Metadata also records stable `agent_id` and the latest `turn`, and is
  atomically replaced. On session restoration, a running record is marked
  interrupted; work is never automatically replayed.
- Final reports remain in the background result artifact. Parent context gets
  a completion notice, not the entire child conversation. Non-command background
  results declare UTF-8 text metadata before writing their complete model result
  to the advertised artifact path. This includes errors and interruptions.
  Filesystem reads retain the complete model result but use ordinary compact
  file summaries instead of raw terminal replay. Command output keeps its
  existing raw artifact representation and byte-preserving replay, even when
  the command emits JSON. Existing artifacts are not reclassified.
- Child usage is recorded in the root usage ledger under the child ID. Ledger
  updates are synchronized so concurrent agents cannot interleave records.
- Child background jobs and isolated worktree editing are PLANNED. Recursive
  delegation remains unsupported.

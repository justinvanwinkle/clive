# Journaled History Design

Date: 2026-08-19
Status: implemented

The contract lives in `spec/shell-interface.md`, under Session Records. This
document records why the design is shaped the way it is, and which
alternatives were rejected.

## Problem

The current history persistence has four defects:

1. `roll_conversation` fires on every retention edit and every compaction.
   Each firing copies the entire active context into a new
   `conversation.NNNN.jsonl` archive and rewrites the active file. A
   tool-heavy session produces dozens of near-identical full snapshots,
   interleaving retention edits and compactions in one confusing numbered
   chain.
2. The on-disk file cannot express an edit. It is the wire context
   materialized, so persisting a mutation to one item means rewriting the
   world. Items have no identity; they are list positions.
3. Compaction is monolithic. Each compaction re-summarizes everything
   before the keep index, including the previous summary, so summarize
   requests grow without bound. The install check discards a finished
   background summary if the conversation changed at all in the meantime.
4. `tool_retention.apply` mutates item dicts in place. Compaction
   snapshots (`tuple(conversation)`) share those dicts, so an edit can
   bleed into a snapshot mid-summarize. On the free-threaded build this
   is a data race, not just a hazard.

## Design summary

The conversation file becomes a journal of operations. The in-memory
working set is maintained live and is never derived at runtime; replay
reconstructs it only at startup. Compaction is incremental (oldest chunk
only), runs in the background, and installs by atomically rewriting the
journal to the materialized state, which bounds file size and load time
for the life of the session. All file access goes through one
synchronized store class. Rows are frozen at append; every change is a
new row.

## Journal format

One `conversation.jsonl` per AI (secondary AIs keep
`conversation.NAME.jsonl`). Append-only between compaction installs.
Each line is one row:

- item row: `{"id": ID, "timestamp": UTC_TIME, "item": ITEM, "kind": KIND}`
- edit row: `{"id": ID, "timestamp": UTC_TIME, "edit": TARGET_ID, "item": ITEM}`
- retention row: an item row with kind `retention` and, for summarization,
  `"replacement": {"edit": TARGET_ID, "item": REPLACEMENT}`.

`timestamp` is the time the store saves a new row. It is an ISO 8601 UTC string
with microseconds and an explicit `+00:00` offset. The store captures it under
its lock, not when the caller prepares a row. This metadata stays outside the
provider-shaped `item`, so timestamps do not enter model context. Edits record
their own save time without changing the original row's timestamp.

Old structured rows and legacy bare items remain loadable without timestamps.
Their time stays unknown. Loading and rewriting do not invent historical times.
Compaction preserves the original timestamp of each retained row identity,
including an item whose edit is materialized. A new summary receives its own
save timestamp. Concurrent rows retain their timestamps unchanged. These wall
timestamps identify saved instants; elapsed operation durations use a separate
monotonic clock.

Row ids are random strings (`secrets.token_hex(8)`), assigned once,
never reused. Edits are local and lossy: the replacement never adds
data; it substitutes a retention summary for the target's verbatim content.

Journal item rows carry a semantic kind outside their provider item.
New ordinary rows have an explicit kind, so an ordinary message beginning
with a historical summary or retention marker cannot become control state.
Only the journal decoder interprets historical markers on untagged rows.
Compaction carries semantic kinds with preserved entries. A pending
instruction update records the ID of its future journal entry before delivery;
recovery checks that ID, independent of message formatting. Existing staged
updates without an ID retain their historical exact-item recovery rule.

Conversation history installs compaction against the current working
set and owns the retention mutation. Compaction policy supplies the covered
identities, replacement summary, and candidate-size check, not journal rows.
Retention's replacement and durable developer item share a single journal
record, so replay cannot observe a replacement without its instruction.
The permanent transcript still renders the developer item separately from
native command artifacts; their bytes are unaffected.

PLANNED: Full and tail transcript replay share semantic interpretation where
their presentation contracts agree. This does not merge the permanent
transcript with the lossy conversation journal.

Compaction installs a `summary` item through rewrite (below). Replay appends
the summary as an item without reapplying compaction.

A line that does not parse as a row (no `id`/`item` shape) is treated as
a legacy bare item and wrapped as an item row at load, which keeps pre-format
sessions loadable. The identity derives from the line number and item contents,
so a later retention row can still refer to that item after reopening.

## Working set and replay (`clive/session/conversation.py`)

`WorkingSet` is the only place that decides what a row means, and
`ConversationHistory` pairs one with the store it was replayed from.

- Runtime: every operation is journaled through the store and applied to
  the working set directly as it happens. The working set is the flat
  list of provider-shaped items handed to the provider client as-is (the
  role the `conversation` list played before), with a parallel list of
  row ids kept aligned. An edit whose target already fell out of the
  working set is discarded on the spot: journaled, nothing to apply it
  to.
- Startup: `replay` folds the journal into a working set. Item rows
  append. Edit rows apply by target id, or are discarded when the target
  is absent (orphans are legal rows that mean nothing). A torn final
  line from a crash is dropped.
- Rows are frozen after creation. Edits replace the reference at the
  target's position; no code mutates an item dict after it is journaled.
  This makes `rows()` snapshots safely shareable across threads without
  deep copies. The freeze is enforced, not conventional: rows are copied
  into `dict` and `list` subclasses whose mutating methods raise
  `TypeError`. Subclasses rather than `MappingProxyType` or tuples,
  because the JSON encoder serializes them unchanged and every
  `isinstance` check in the provider adapters keeps working, so no
  serialization site had to learn about the frozen types.
  `tool_retention.apply` therefore builds a replacement item rather than
  assigning into the one it found, which also removes an existing race
  against a compaction reading the same dicts.
- `ConversationHistory.snapshot()` returns the items, their row ids, and
  the `through` boundary in one call, all derived from a single
  `rows()`. Compaction plans against that rather than against the live
  working set, so what it planned and the boundary it hands back to
  `rewrite` describe the same instant.
- After a rewrite the working set is rebuilt from the merged rows the
  store returns, which keeps the invariant that the context in memory is
  exactly the replay of the journal on disk.

## HistoryStore (`clive/session/journal.py`)

Owns all access to the journal file in both directions. Internally
locked; any thread may call it. Knows row format (lines, JSON, the `id`
key) and nothing about row meaning.

- `HistoryStore(path, *, clock=UTC_CLOCK)`: reads the file once into a row list.
  It truncates a torn final line before accepting appends, and adds the missing
  delimiter if the final record is complete. Otherwise the next append could
  become part of that final line and disappear on reopen. Malformed records
  are reported with their path and line number and excluded from replay. Bare
  legacy items still load. The file is not read again while the store is open.
- `append(row)`: under the lock, capture the UTC timestamp and write the entire
  line before adding it to the in-memory list. On a write error, truncate to
  the pre-append length; if truncation fails, close the append handle. No
  failed row remains buffered for a later append. The clock is injectable for
  tests and must return a timezone-aware datetime. A non-UTC value is normalized
  to UTC. A naive value fails before writing.
- `rows()`: under the lock, return a copied tuple of the row list.
- `rewrite(compacted, through) -> merged rows`: the compaction install.
  See merge below. The lock is held across the entire operation: merge,
  staging, file sync, replacement, and directory sync. Before replacement the
  old journal is still writable. After replacement the append handle, rows,
  and working set use the new journal even if directory sync fails. That
  failure is reported as an installed replacement whose finalization failed,
  not as a rollback. An append that arrives during a rewrite waits and lands
  in whichever file is installed when the rewrite returns.
- `close()`.

### Rewrite merge

`compacted` is the caller's row sequence, built off-lock from an earlier
read. `through` is the id of the last row that read saw. Row order never
changes on either side, so a two-pointer id-zipper suffices:

1. Find `through` in the current list. Everything up to and including it
   is the prefix the caller read; everything after it arrived while the
   caller worked.
2. Walk `compacted` and the prefix together. A compacted row whose id is
   not in the prefix is new (the summary): write it. A compacted row
   whose id is in the prefix: advance the prefix pointer to it and write
   it. Prefix rows skipped in between are the ones it replaced.
3. Every prefix row the compacted sequence did not claim is dropped, and
   the rows after the prefix are carried into the new file verbatim, in
   order.

`through` is what makes this decidable: a dropped row and a concurrently
appended row are both absent from `compacted`, and nothing else in the
journal separates them. Without it, a compaction that keeps nothing but
its summary reads as "the caller dropped nothing and everything is
concurrent", and the rewrite keeps the whole journal. The first
implementation had exactly that bug, and the test asserting the file
shrinks is what found it.

If carried rows are out of order or `through` is no longer present, the
rewrite is rejected before replacing the journal. The current history stays
intact: without a valid boundary and row order, the merge cannot safely tell
which rows were replaced. Clive reports the conflict without ending the session.

Crash contract: a crash before replacement begins leaves the old journal
valid and the compaction simply did not happen (regenerated on next
trigger). A crash during replacement may recover either complete journal.
Once the containing-directory fsync completes, the new state is durable.
There is no window with neither. If finalization fails after replacement,
Clive uses the installed history, rebases instructions, and reports the
installed summary and before/after metrics alongside the error. A directory
sync failure leaves crash durability unconfirmed; it does not undo the live
replacement. Manual compaction stops rather than attempting another chunk.

## Compaction

- Trigger: reported input at least `[compaction].trigger_tokens`.
  The primary AI checks after every provider response and its complete tool
  round, not only after finishing the user's request. All tool results and
  durable retention records are journaled before the snapshot is taken.
  The request, usage, tools, instructions, and ephemeral-tail metadata all
  come from that same provider response.
- The background thread summarizes only the oldest chunk of the working
  set: bounded size, cut at a user-message boundary. Requests are
  roughly constant-size instead of growing. The default maximum is 120000
  estimated tokens. Planning measures the same sanitized, framed summary
  request that generation sends, including JSON and XML escaping.
  The cut is the last boundary within `max_chunk_tokens`, so the bound is
  respected by stopping early. Splitting a turn to respect it would hand the
  summarizer a call without its result, so a turn too large for the
  bound is summarized whole instead.
  Leading summaries and retention items stay with the first complete
  user turn, even when that combined chunk exceeds the bound.
- Install runs on the session thread before each primary provider request.
  The conversation owner writes the summary, durable retention items pinned
  out of the chunk, and the retained tail. An edit inside the covered span
  since the plan was made is subsumed by the summary: the verbatim data
  was already consumed, and compressing it away was the point. The
  concurrent tail is preserved by the merge.
  Installation reads a fresh snapshot and replaces only the item IDs
  covered by the original plan. It carries current uncovered items
  unchanged, including retention edits to those items.
  The rewrite uses the fresh snapshot boundary.
  The next request and instruction report are rebuilt after installation.
  A ready summary does not wait for the whole user request to finish.
  A snapshot can end between complete tool rounds while that request is
  still active. User-message boundaries inside the snapshot remain intact,
  and a snapshot never ends between a tool call and its result.
  Subagents retain synchronous compaction after each complete response and
  tool round.
- Context estimates count encrypted reasoning with one estimated token per
  four encoded characters, rounded up. The regular text estimator counts
  the item's remaining visible fields. This is a conservative heuristic,
  not a measured reasoning-token count. Provider-reported input remains
  authoritative for the automatic trigger. When a measured request contains
  encrypted reasoning and its reported input token count is lower than the
  heuristic estimate while covering the readable request tokens, compaction
  calibrates encrypted reasoning token weight to match the reported input
  count for tail retention and before/after progress estimates.
  The text-only summary request excludes encrypted reasoning payloads and
  reasoning items with no visible summary or content. Visible reasoning
  summaries and other conversation content remain in that request. The live
  journal retains the original encrypted items until compaction replaces
  their covered span. Summary-input budgeting and provider-context estimates
  therefore measure different representations.
  Each AI session runs compaction through an isolated client forked from its
  model client with a `-compaction` cache key suffix, so summary requests do
  not block active turns, clobber WebSocket continuation state, or evict the
  conversation's prompt cache.
- Before rewriting, compaction compares the complete candidate context
  against that fresh snapshot. The estimate includes the wrapped summary
  and pinned retention items. If the estimate does not decrease,
  compaction reports failure and leaves the context and journal unchanged.
  Successful before/after metrics use the installation snapshot, not the
  earlier planning snapshot. Retention edits to covered items can shrink
  that snapshot and cause a previously useful summary to be rejected.
- Each compaction includes existing summaries in the chunk it summarizes.
  The installed history has one summary at its head, followed by durable
  retention items and the retained tail.
- Every manual result and every completed automatic install is appended to the
  session's `compactions.jsonl` diagnostic ledger. This ledger is not provider
  context and does not participate in journal rewrite or compaction planning.
- `/compact` runs consecutive chunks synchronously through the same path
  until the estimated request fits `target_tokens`. It infers fixed prompt
  and tool overhead once from the last request and its reported usage.
  It also reserves runtime instructions. It does not inflate reported usage
  to the automatic trigger. The fixed overhead remains constant throughout
  the sequence while the live conversation shrinks.
  Runtime items inside the measured request are reserved separately from
  inferred overhead. Instructions sent outside that item list already
  contribute to measured overhead. Their known size is a minimum
  reservation, not an additional copy of that cost.
  If automatic work is pending, the command waits for and installs it before
  checking whether more chunks are needed. Each completed chunk reports
  progress with the remaining estimated input size and target.
  A context already within the target needs no summary request.
- Manual results report aggregate before/after metrics. If a later chunk
  fails, cannot reduce the context, or is cancelled, completed reductions
  remain saved. The result reports the stopping reason and final estimate
  rather than success above the target. Fixed overhead that cannot fit the
  target produces an explicit failure without further summary requests.
  Instruction state rebases if any chunk was installed, including partial
  failure. Cancellation interrupts the active request, including pending
  background work, and prevents installation of a cancelled summary.
- Only one compaction runs at a time.

## Bounds

- File size: resets to roughly the working set at each install; between
  installs it grows by appended rows, bounded by the compaction trigger
  plus tool churn. Constant per session regardless of session length.
- Load: one forward pass over that bounded file. Memory during replay is
  bounded by the working set, not file size.
- Disk: one file per AI plus one temp during a swap. The
  `conversation.NNNN.jsonl` archive chain no longer exists.

## What is deliberately not kept

- No lineage or audit role for the journal. `prefix.log` remains the one
  permanent transcript. Superseded and compacted rows are dropped at the
  next rewrite.
- No offsets, no manifest, no segment files, no compact row kind, no
  CAS token. Each was considered and rejected during design: offsets
  bind the design to byte layout, so a logically identical file resolves
  differently; a manifest and segment files add a consistency surface
  and a garbage-collection problem this workload does not need;
  applying edits at read time rather than at write time is what creates
  orphaned edits in the first place; and a compare-and-swap token
  detects staleness where passing `through` makes the merge total under
  any interleaving instead.

## Where it lives

- `clive/session/journal.py`: `HistoryStore`, row constructors, the
  merge.
- `clive/session/conversation.py`: `WorkingSet`, `replay`,
  `ConversationHistory`.
- `clive/session/compaction.py`: chunk and chain-merge planning,
  compacted-sequence construction, install via `rewrite`.
- `clive/session/history.py`: `append_interaction` and the prefix-log
  and restart-history helpers that are not part of the journal.
- `clive/session/tool_retention.py`, `clive/session/loop.py`,
  `clive/app.py`: callers, which now pass one `ConversationHistory`
  where they passed a conversation list and an open file.
- `clive/constants.py`, `clive/default.toml`: row keys and the summary
  marker; `max_chunk_tokens` alongside the
  existing compaction tunables.
- Tests: `tests/session/test_journal.py` covers replay, orphaned edits,
  the concurrent tail, the file staying bounded, torn lines, and legacy
  bare-item files; `tests/session/test_compaction.py` covers incremental
  chunking and the chain merge.

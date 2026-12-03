# AIRC

Status: IMPLEMENTED

## Shared channel

- When tools are enabled, one session-owned `AircChannel` serves the primary
  AI, secondary AIs, and subagents. Every message is public within that session.
  There are no private channels or direct-message records. Secondary AIs can
  use AIRC without gaining access to ordinary workspace tools.
- Each AI has a registered short ID. Primary and secondary IDs come from the
  AI configuration; a child's ID is its stable `agent_id`. Matching is exact
  and case-sensitive. Channel reads list registered participants.
- The `airc` session tool accepts `action="post"` with `text`, or
  `action="read"` with an optional nonnegative `after` message ID. The sender is
  bound to the calling AI and cannot be supplied in tool arguments. Both
  workspace and read-only children receive the tool; recursive delegation and
  background-tool restrictions are unchanged.
- Posts are serialized under a channel-owned lock and appended to the root
  session's `airc.jsonl` before notification. Records include a monotonically
  increasing ID, sender, sender kind, text, timestamp, resolved mentions and
  unresolved mentions. Reading after an ID returns the next page, `next_after`,
  `more`, and the participant directory. Agent reads also include the caller's
  own short ID. Reads do not consume public messages. Sender kind distinguishes
  human input from an AI configured with the valid ID `user`.
- `[airc].max_message_chars` bounds one post (default 8000); `read_limit` bounds
  one read page (default 50). Both must be positive integers. Oversize posts,
  invalid arguments and invalid cursors return errors without posting.
- Callback failures are reported separately from persistence: an already
  committed message remains posted, and its mention notifications remain
  queued. Callbacks execute outside the channel lock. A callback admitted
  before registration closes may finish afterwards.

## Mention delivery

- `@ID` queues that public message for the addressed AI's next model-request
  boundary. Mention detection excludes email addresses and partial ID matches.
  Repeated mentions of an ID in one message produce one notification.
- Delivery appends attributed channel content to the recipient's conversation
  as user-role communication, not system or developer instructions. A mention
  is acknowledged only after it has been journaled. New arrivals cannot be
  erased when an earlier snapshot is acknowledged.
- Messages without a mention require the AI to explicitly read the channel.
  Explicit reads do not consume pending mention notifications. Mentioned
  messages may therefore also appear in an explicit read result.
- Mentions do not start model turns for idle or finished agents. A successfully
  finished child retains its pending mentions until an explicit resumption.
- Restoring a session makes the persisted channel transcript readable but does
  not replay old notifications, callbacks, interrupts, or child execution.
  Persisted notification cursors across process restarts are PLANNED.
- A damaged or unreadable transcript disables AIRC for that session startup,
  reports its path and error, and leaves the file untouched. The primary
  conversation and prompt remain available.

## Child interruption

```text
/interrupt @bki9ed stop the current approach and explain what's blocking you
```

- The command is channel text. `ChildSession` monitors posts and interprets an
  initial `/interrupt` command addressed to its own ID; neither the channel nor
  the posting tool cancels work. Ordinary mentions and commands embedded in
  quoted or other text do not interrupt execution.
- Any channel participant, including the user, can request a child interrupt.
  Primary and secondary interactive AI sessions receive mentions but do not
  interpret `/interrupt` as cancellation in this increment.
- An active child requests cancellation of the current provider/tool attempt,
  then waits for its runner to unwind before starting a replacement attempt.
  There is never overlapping execution within one child. Interruption does
  not undo file edits, commands, or external effects. Recorded results remain;
  unanswered tool calls are repaired before the next request. No later tool
  in a cancelled batch starts after cancellation has been observed.
- An AIRC interrupt preserves the assignment's background job ID, public turn
  counter, clients, tools, original deadline, and cumulative tool-round budget.
  The parent context and original assignment are not appended again. The
  continuation receives the channel message and an interruption notice.
- An interrupted initial setup closes incomplete resources before retrying
  within the same deadline. Commands posted before an attempt's admission
  cannot cancel that attempt through a delayed callback; their mentions remain
  available for normal delivery. Already-journaled commands are not reapplied
  as control actions.
- Assignment timeout, explicit background `kill`, and shutdown are terminal.
  They take precedence over AIRC continuation and cannot be cleared by it.
  Late messages after completion remain queued for explicit resumption.
- Cancellation is cooperative. Shell/provider cancellation uses the existing
  cancellation facilities; shared MCP work may finish or hit its existing
  request timeout before the child can continue. Cancellation requests are
  distinct from confirmation that work has stopped.
- Interrupting a changed-model seed leader preserves the existing seed failure
  policy: its waiting cohort fails instead of starting simultaneous cold
  requests. Other nonwaiting siblings continue independently.

## User commands

- Terminal results use IRC-style `[HH:MM:SSZ] <sender> message` lines, with
  indented multiline continuations. Reads show a compact participant roster
  and a continuation command when another page exists. Errors and unresolved
  recipients appear as channel notices. Tool invocation arguments are not
  echoed above the chat result. Agent tool results and `airc.jsonl` retain their
  structured records. Mention transcripts keep the full input hidden and show
  the same chat-line representation on replay.
- `/airc TEXT` posts user text. `/airc` reads the first page and participant
  directory. `/airc /read AFTER` reads a subsequent page.
- `/interrupt @ID REASON` posts that exact command to the same channel.
  `/airc /interrupt @ID REASON` is equivalent.
- Interactive AIRC commands are handled by the input thread, so the user can
  reach a child while the primary session worker is waiting on model or tool
  work. These commands do not start a primary model turn. Posting and read
  results are displayed; channel text is persisted in `airc.jsonl`.
  Their own deferred input is committed immediately without consuming an
  earlier ordinary submission still queued for the session worker.

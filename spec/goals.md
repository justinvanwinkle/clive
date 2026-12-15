# Session goals

`/goal [--budget N] OBJECTIVE` starts work immediately in the primary AI's
conversation. The optional budget is a positive integer. Without one, work
can continue indefinitely. Only a completed goal can be replaced directly.

- `/goal` or `/goal status` shows the objective, state, active elapsed time,
  tokens used and remaining budget.
- `/goal pause` stops continuation at a command boundary. Interrupt the
  current request to pause without waiting for the turn to finish.
- `/goal resume [--budget N]` restarts a paused, blocked or budget-limited
  goal. It preserves usage and resets the blocker audit. N sets the new
  total, not an increment, and must exceed the tokens already used.
- `/goal clear` deletes the saved goal, not the conversation or its effects.

`clive/session/goals.py` owns one goal per session. It atomically replaces
`goal.json` in the session directory on state changes, turn starts and usage
updates. Reopening a session never starts autonomous work: a previously
active goal becomes paused when loaded. Normal conversations do not need
the file. Clearing a goal does not require reading it first.

## Execution

The session loop submits start and resume as user input. While active, each
primary turn receives the original objective as user data, progress and
completion checks, the turn number since activation and the budget at turn
start. This temporary instruction is independent of conversation compaction.
Automatic turns do not add user submissions. A final answer alone does not
end the goal. Queued interactive input takes priority over continuation.
While primary background work is pending, the normal completion notification
or user input wakes the session instead of repeated automatic requests.

Only the primary AI pursuing a goal receives `update_goal`. It cannot start,
resume or change the objective or budget. The model must verify every
requirement from current evidence before reporting `complete`. It may request
`paused` only at the user's direction. For `blocked`, the runtime requires
at least three turns since activation; the model determines whether the same
obstacle prevented useful progress for three consecutive turns. A successful
update prevents later calls in the batch and allows one tool-free summary.

For every primary response during pursuit, charge reported input plus output
tokens, including cached input. Exclude other agents, auxiliary requests and
the post-update summary. A response can overshoot the budget. At or above
the limit, record `budget_limited`, reject outstanding tool calls and stop
without another request. Missing usage, cancellation, request errors and
the tool round limit pause pursuit rather than triggering an automatic retry.
Stopping continuation does not cancel previously launched jobs.

# Multicall frontend

Status: IMPLEMENTED

- `clive/session/multicall.py` implements a submission frontend over ordinary
  tool dispatch. Sessions with a tool client advertise `multi_tool_use_parallel`
  as a provider-safe function name. `multi_tool_use.parallel` is also accepted
  as a response call name. Tool-disabled sessions do not advertise the wrapper.
- Arguments contain `tool_uses`, a nonempty array, and optional `cwd`.
  The wrapper accepts but ignores `cwd` because grouping has no directory
  effects. Each leaf uses its own explicit override or the calling agent's
  default at dispatch. An override on the wrapper does not propagate to leaves.
  Each entry contains
  exactly `recipient_name` and `parameters`, an object of ordinary tool
  arguments. Recipient names match the originating request's offered catalog,
  either exactly or after removing one `functions.` prefix. Exact names take
  precedence. The wrapper requires no operation key; leaf tools retain their
  own key requirements.
- Entries may contain nested wrappers using either wrapper name, optionally
  prefixed with `functions.`. Nesting flattens depth first in listed order.
  It creates no additional model rounds, workers, or execution barriers.
- The complete wrapper structure, recipient availability, and parameter object
  shapes are validated before any of its entries run. A malformed wrapper or
  unavailable recipient rejects that wrapper without submitting any leaves.
  Leaf argument validation remains owned by each ordinary tool. An individual
  tool error does not prevent subsequent independent calls from being tried.
- Successful wrappers become ordinary function-call items before journaling
  and dispatch. Each leaf receives a fresh call ID distinct from existing
  history and other calls in the response. Subsequent provider requests carry
  these normalized calls and individual results, not an aggregate wrapper
  result. Unwrapped native calls retain their IDs and arguments. Expanded
  leaves pass their decoded arguments directly to the same dispatch path as
  native calls; the provider history still stores provider-shaped calls.
- The original wrapper is preserved as a hidden audit record in `prefix.log`.
  Rejected wrappers retain their original call ID under the portable name,
  with empty arguments and one explicit error result. Malformed JSON is never
  replayed to a provider. Excessive JSON nesting is a recoverable error.
- All normalized calls use the existing dispatch path, including instruction
  discovery, child access restrictions, per-tool validation, timeouts, output
  artifacts, read baselines, retention, cancellation, and tool-round budgets.
  A wrapper cannot make unavailable job controls or recursive delegation
  available to a child. A response containing wrappers consumes the same
  budget as an equivalent response containing native calls.
- Dispatch submits calls in listed order without intervening model requests.
  Foreground calls still finish before the next call is dispatched. Subagents
  return immediately, and ordinary calls with `background: true` return job
  handles, so their work can overlap. The frontend does not add foreground
  concurrency or change existing job limits, seeding, or notifications.
- Cancellation stops further dispatch. Completed leaf results remain in the
  journal, and unanswered normalized calls use the existing recovery path;
  restoring a session never replays their effects automatically.

# Responses WebSocket transport

`ResponsesWebSocketClient` owns one synchronous connection and its continuation
state. A condition serializes complete requests with a timed, cancellable wait.
Each client has its own connection, compression history, and transcript
snapshots.

The transport upgrades TLS endpoints, or plain HTTP on loopback for tests. It
replaces the HTTP Responses beta header with the WebSocket Responses beta. It
sends `response.create` as UTF-8 JSON text without `stream`, `stream_options`,
or `background`.

`WebSocketConnection` owns the socket, TLS connection, framing, and compression
state. It uses Python's standard library and runs on the existing provider
worker thread. It masks client frames and validates incoming frame flags,
fragmentation, control frames, text encoding, and aggregate message size.
Receive handles ping, pong, and close frames without an asynchronous runtime.
An owned reader thread keeps control frames responsive between requests. A
single pending-message slot bounds queued data, including empty messages.
HTTP CONNECT proxies use the standard proxy settings and bypass rules.
HTTPS and SOCKS proxy URLs fail explicitly rather than bypassing the proxy.

## Compression

When enabled, the client offers `permessage-deflate` with context takeover
allowed in both directions. The configured level controls its outgoing
compressor. The peer can decline compression or require context resets. The
transport logs the negotiated extension. Disabling compression offers no
compression extension. It does not wrap WebSocket messages in HTTP zstd.

## Continuation

The adapter explicitly accepts a validated `response.completed` while the
request still owns the connection. Acceptance installs a deep snapshot of the
full request, returned output, and response ID. Iteration alone never accepts a
response. Leaving an unaccepted terminal response discards the connection and
snapshot.

An exact match of request options and the previous input/output prefix permits
the next request to send only new input with `previous_response_id`. Edits,
compaction, changed options, new credentials, and fresh connections require full
input. Providers can explicitly disable continuation without disabling sockets.
Streamed output items take precedence over completed output because providers
can re-encrypt reasoning at completion.

Continuation comparison and history recording apply the same replay
projection. The projection removes only the top-level response item ID;
call IDs and replayable reasoning remain intact.

An explicit `previous_response_not_found` rejection permits one full-input
retry on a fresh connection, only for an incremental request before generation
output arrives. The transport itself does not replay disconnects or uncertain
writes. The Responses adapter owns the bounded reconnect policy below.
Authentication failures remain authentication failures.
Unsupported upgrade statuses raise `WebSocketUnavailable` before any generation
request is sent, allowing the owner to choose HTTP fallback.

## Lifecycle

Changed headers and configured connection age rotate the connection. Closing a
client prevents reopening it and interrupts an active request. Cancellation
breaks an active socket through the existing cancellation scope. The wire
connection attaches its socket to that scope during opening and after TLS
wrapping. Socket I/O uses the configured opening or request timeout. System DNS
resolution retains the platform resolver's behavior. Failed or
abandoned streams discard their connection and continuation state.

The transport requires one `response.created` identity and rejects events for a
different response. Completed, failed, and incomplete responses terminate the
stream. The provider adapter validates response contents and reports errors at
the interactive boundary. The transport logs time to the first event without
logging credentials or message contents.
Reader threads have identifiable labels and log normal exit. Closing a
connection records its start and elapsed completion time. A reader still alive
after the bounded join produces a warning instead of silently returning.

The Codex `response.done` terminal alias uses its response status to select
completed, incomplete, or failed handling. Legacy alias events without a status
use completed handling. Other statuses fail rather than becoming successful
completions. A following peer close does not invalidate a validated terminal
response already delivered by the stream.

Peer-close errors retain the received close status and reason. Socket EOF
without a Close frame is reported separately. Request failures log the phase,
response ID, last received event type, and elapsed time without logging request
contents.

## Recovery

The Responses adapter retries `ConnectionClosed` errors with no close code or
codes 1001, 1011, 1012, 1013, and 1014. These include abrupt socket EOF and
service restart (1012). It also retries transient `error` and `response.failed`
events (`server_error`, `server_is_overloaded`, `rate_limit_exceeded`, and
`service_unavailable_error`) when no response text has streamed. Other socket
errors, protocol errors, authentication failures, and normal closure (1000)
retain their existing failure behavior.

Each interrupted response permits at most `len(http.retry_delays_seconds)`
additional attempts. Retryable closes and transient response errors share
that budget, using each configured delay once. Cancellation interrupts the
retry wait. Exhausting the budget reports the error at the existing session
boundary.

The transport discards failed connections and their continuation snapshots
before retry. The adapter sends the original full request input, including
completed tool results, on a fresh connection. It restarts only the interrupted
generation, not the turn. The session executes tools only after the adapter
returns a validated terminal response. Unfinished output items therefore do not
execute or enter conversation history. Already displayed partial text remains
in the terminal journal. A separate provider notice marks the unfinished
response as discarded and reports the retry delay and budget. The notice is
not model text and does not enter conversation history. A validated terminal
response followed by a peer closure does not retry.

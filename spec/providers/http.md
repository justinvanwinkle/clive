# Shared Provider HTTP Transport

Status: IMPLEMENTED

## Request and Error Contracts

- One streaming request pipeline encodes the request, opens the selected
  transport, and attaches and decodes the response. Identity
  encoding sends compact UTF-8 JSON. Provider requests that support zstd use
  `transport.http_compression_level`, which defaults to 4. Both paths supply
  the same content type and content/accept encoding defaults.
- `transport.http_compression = false` disables provider request compression
  and advertises `Accept-Encoding: identity`, including subscription headers.
  Enabling it does not add request zstd to endpoints without that capability.
- Caller headers override defaults case-insensitively without creating duplicate
  header names or mutating the supplied mapping.
- `request_json` accepts an already encoded request body, including OAuth form
  data. It preserves those bytes and the caller's content type instead of
  applying the streaming JSON encoder.
- For identity and zstd bodies, all three paths normalize rejected HTTP
  responses into `HttpError` with the response status, decoded body, and
  original headers. Headers retain repeated values and remain available after
  the response is closed. Invalid UTF-8 in the decoded body uses replacement
  characters.
- Unsupported request or response encodings fail explicitly rather than silently
  choosing a different encoding.
- Zstd-decoded streams retain the underlying HTTP status and headers. Provider
  limit capture therefore works for compressed successes as well as errors,
  including requests routed through an HTTP proxy.
- Direct and urllib requests share one per-call logging policy. Start records
  include method, sanitized URL, and timeout; completion and failure records
  include status, request ID, and elapsed milliseconds. Failures also identify
  the exception type. URL credentials and query strings are never logged.
  Errors retain the transport's original exception type in the log before any
  cancellation or HTTP-error translation.
- Rejected responses also produce a warning containing the status, request ID,
  and complete decoded response body before retrying or raising `HttpError`.
  This applies to direct, urllib/proxy, and JSON requests, including compressed
  error bodies. The body uses a quoted representation so embedded newlines and
  control characters cannot forge log records. No request payload or headers
  are added to the log; server-returned bodies may contain sensitive data and
  must be reviewed before sharing session logs.

## Transport Ownership

- Closing the streaming transport rejects new requests and retries on
  both direct and urllib routes. The active consumer still owns its response.
- Direct requests retain their existing connection pool. Proxy selection and
  urllib's proxy, redirect, and TLS handling remain transport-specific.
- Streaming requests use their caller-supplied socket timeout. Each delay
  in `[http].retry_delays_seconds` permits one extra startup attempt; an
  empty list disables retries. A retry may start only within one configured
  socket timeout of the initial attempt, including time spent waiting
  between attempts. Each admitted attempt still uses the socket timeout;
  there is no deadline for the entire response.
- Startup retries cover timeout and connection exceptions on direct sockets,
  known transient network error codes (including temporary DNS failure) on
  direct or proxy routes, and HTTP 408, 429, 500, 502, 503, 504, and 529.
  Other errors (for example, certificate verification and permanent DNS
  failures) are returned as-is. Exhaustion reports the most recent failure.
  Consumption failures after the HTTP stream opens are not retried by the
  transport.
- Cancellation before opening sends no request. Cancellation during a blocked
  response read remains distinct from a socket timeout, and cancellation tokens
  may be reset for a later request.
- Cancellation retains the socket needed to wake a blocked reader, not a second
  ownership reference to the response. Attaching an already-cancelled response
  still closes it immediately; otherwise the consuming transport closes it.
- The urllib response context closes rejected responses while translating
  errors. The direct transport keeps responsibility for draining, closing, or
  returning its connection to the pool.

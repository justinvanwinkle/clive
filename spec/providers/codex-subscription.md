# Codex Subscription

Status: IMPLEMENTED

## Authentication

- Codex API and OAuth defaults live under `[codex]` and `[codex.oauth]` in
  `clive/default.toml`. The merged `[codex]` section is passed to the Codex
  adapter, and only its `[oauth]` subsection is passed to authentication.
- `/login` starts OpenAI's browser authorization flow with Proof Key for Code
  Exchange (PKCE) for a ChatGPT subscription.
- Clive starts a temporary callback server on `localhost:1455`, prints the
  authorization URL, and attempts to open it in the default browser. OpenAI
  allow-lists this redirect URI; arbitrary callback ports are not accepted.
- Clive validates the callback state before accepting its authorization code.
- The authorization URL carries the `[codex.oauth] originator` value, which
  defaults to the same `codex_cli_rs` identity as API requests.
- Login ends when authorization succeeds, OpenAI returns an error, the user
  interrupts it, or five minutes pass.
- Clive exchanges the authorization code for access, refresh, and ID tokens.
- Clive derives the ChatGPT account ID from the returned ID or access token.
- Clive stores the access token, refresh token, account ID, and expiration time
  in `$XDG_DATA_HOME/clive/auth.json`. When `XDG_DATA_HOME` is unset, it uses
  `~/.local/share/clive/auth.json`.
- The credential directory and file are readable only by their owner.
- Clive refreshes an access token before making a request when it expires in
  less than 60 seconds. Clients sharing a credential file serialize the read,
  refresh, and replacement under its file lock, including across processes.
- `/logout` deletes stored credentials under the same lock, so a refresh
  already in progress cannot restore the credentials after logout returns.
- `/status` reports whether Clive is signed in. It never prints a token.

## Responses API

Codex HTTP requests use `codex.responses_beta` for `OpenAI-Beta`. Responses
WebSocket handshakes use `transport.websocket_responses_beta` instead.

- Clive prefers a persistent WebSocket connection for Codex. Its
  standard-library transport handles the upgrade, verified TLS, framing, and
  negotiated `permessage-deflate` compression on the existing provider worker
  thread. HTTP and SSE also use Python's standard library.
- Root `[transport]` settings control transport selection and compression as
  `spec/providers/general-providers.md` describes. WebSocket compression
  defaults to enabled at level 4 and permits compression history across
  messages.
- HTTP fallback compresses Codex JSON bodies with zstd level 4 by default,
  advertises `Accept-Encoding: zstd`, and decodes zstd streams before SSE
  parsing. Disabling HTTP compression sends identity request and response
  encoding preferences. The zstd level is configurable independently of deflate.
- OAuth form requests remain identity-encoded because OpenAI's token endpoint
  rejects zstd request bodies. Clive advertises and decodes zstd OAuth
  responses.
- Clive sends ordinary shell input to the OpenAI Responses-compatible Codex
  endpoint using `gpt-6.3-astra` with medium reasoning effort by default.
- The `sol` and `astra` aliases select `gpt-6.2-sol` and `gpt-6.3-astra`.
  `astra-fast` and `astra-ultrafast` both select GPT-6.3 Astra by default.
  Clive requests Ultra Fast even though support for that tier is unconfirmed.
  GPT-6.3 Astra and GPT-6.2 Astra and Sol support low, medium, high, xhigh,
  and max reasoning effort. A request for none maps to low. Older explicit
  model IDs retain their effort support. Model metadata does not establish
  account access.
- Append `@fast` or `@ultrafast` to a Codex model ID to request the Fast or
  Ultra Fast service tier. Clive keeps the suffix in the selected model ID so
  switching and resuming preserve the choice. It uses the base model's
  capabilities and sends the base model ID with `service_tier: "priority"` or
  `service_tier: "ultrafast"`, respectively, over either transport. Without a
  suffix Clive omits the tier. Faster tiers are opt-in because they can use
  more plan quota, and the ChatGPT account and model must support the tier.
- Requests use the OAuth bearer token and ChatGPT account ID and send the
  `originator` header configured by `[codex] originator`, which defaults to
  `codex_cli_rs`, the identity OpenAI's Codex CLI sends. Clive presents
  that originator rather than its own name.
- Providers build independent `LLMClient` objects for foreground and secondary
  use, including subagents and conversation compaction. Every client sends a
  `prompt_cache_key` and matching
  HTTP `session-id` header for cache routing affinity. That identity is per
  conversation rather than
  per session. The primary AI sends the stable session directory name; every
  other conversation in the session sends that name suffixed with its own AI
  name, subagent agent ID, or `-compaction` for compaction summary requests.
  Conversations that diverge therefore route to
  separate cache slots instead of evicting each other. Branch identity is
  separate from this affinity. There is no `session_id` body field.
- Client objects own their transport lifecycle and WebSocket continuation
  state. A first WebSocket request sends full input. Following requests send
  `previous_response_id` and only new items when the earlier input and output
  remain an exact prefix and the request options match. State is installed only
  after successful response validation. HTTP requests always send full input.
- A changed prefix, changed model or options, refreshed authentication, or a
  replaced connection prevents incremental continuation. The next request sends
  full input without a previous-response ID.
- A client pools direct HTTP connections, drains completed response bodies
  before reuse, discards cancelled or failed connections, and closes idle
  connections at client shutdown. Proxy-routed requests retain urllib's proxy
  behavior and use one connection per request.
- HTTP stream establishment uses the [shared transport retry policy](http.md).
- A transient `error` or `response.failed` event (`server_error`,
  `server_is_overloaded`, `rate_limit_exceeded`, or
  `service_unavailable_error`) is retried when no response text has streamed.
  Each delay in `[http].retry_delays_seconds` permits one such retry.
  A streamed reasoning summary is closed and retained before retry. Response
  failures after response text close the streamed `<response>` and are reported
  without retry because replay could duplicate an incomplete response.
- Requests do not ask the server to store responses.
- Requests send the system prompt in the top-level `instructions` field.
- Requests ask the model to produce automatic reasoning summaries. Clive
  displays and records summary deltas as they arrive, so the wait before the
  first response token is visible rather than silent.
- Clive prints response text deltas as they arrive and prints a newline when
  the response completes.
- The adapter yields raw reasoning and text content events. Each output-item
  completion ends the active content boundary. The interactive session formats
  these events into transcript elements as `spec/providers/transcript.md`
  specifies. Clean calls consume the same raw events without transcript markup.
- Clive reads token and prompt-cache usage from the final `response.completed`
  event and records it separately from conversation history.
- `conversation.jsonl` stores one complete Responses API item per line. Clive
  appends each user and Clive message, then every item from `response.output`.
  Clive omits each output item's top-level `id`, as required for stateless Codex
  replay, and preserves every other field, including `call_id`, encrypted
  reasoning, status, and assistant phase data.
- Requests include encrypted reasoning content so stateless replay can preserve
  every model output item required by later turns.
- Every request is built from the complete ordered item sequence from the active
  `conversation.jsonl` plus the new user item. The WebSocket transport may
  transmit only its new suffix. Existing items within a request snapshot remain
  unchanged when inherited by a subagent. Retention and compaction may change
  the parent's working set independently. The journal and atomic rewrite
  contract is specified in `spec/journaled-history.md`.
- `prefix.log` separately records the human-readable XML stream without terminal
  color escapes and places a newline after every complete fragment. Every item
  written to `conversation.jsonl` produces one, including the reasoning and
  function-call items that carry no displayable response text. The Session
  Records section of the shell interface specification states that contract.
- If no credentials exist, ordinary input tells the user to run `/login` and
  makes no API request.
- HTTP failures and malformed event streams fail visibly; Clive does not
  replace them with plausible model output.

## Compatibility Boundary

The Codex subscription endpoint is used by OpenAI's Codex client but is not a
documented third-party API contract. All endpoint-specific URLs, headers, and
OAuth details remain isolated in the Codex adapter so they can change without
altering the shell or generic Responses client.

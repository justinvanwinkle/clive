# General Providers

Status: IMPLEMENTED

## Configuration

- `[providers.NAME]` defines an arbitrary named provider. The name is valid in
  the top-level `provider`, `--model PROVIDER/MODEL`, and `ai.secondary`
  settings.
- Each definition requires `protocol`, `endpoint`, and `model`.
- `protocol` accepts `openai-chat`, `openai-responses`, or `anthropic`.
- `api_key_env` lists environment variables in priority order. `api_key_file`
  optionally names a plain-text key file. Environment credentials take
  precedence over the file. `api_key` stores a key directly in the provider
  configuration; credential precedence is environment, inline key, then file.
- `api_key_json_path` optionally traverses object keys in an `api_key_file`
  containing JSON instead of treating that file as plain text.
- `headers` adds fixed request headers. `max_tokens` defaults to 64000 and
  `reasoning_effort` defaults to `medium`.
- `websocket` declares support for Responses WebSocket messages on an otherwise
  unknown endpoint. It defaults to false and requires `openai-responses`.
  The verified OpenAI and xAI Responses hosts enable this capability
  automatically. Meta remains HTTP even though it uses Responses messages.
- Unknown fields, unsupported protocols, missing credentials, and malformed
  values fail configuration loading visibly.
- `clive models` uses models.dev for named providers in its catalog and falls
  back to the configured model for a provider absent from that catalog.
- The OpenAI catalog includes verified release supplements for `gpt-6.2-astra`,
  `gpt-6.2-sol`, and `gpt-6.3-astra`. When models.dev omits one of these models,
  Clive supplies its 1,050,000-token context window and reasoning capability.
  On catalog I/O failure, compaction uses the same verified context window.
  Existing metadata takes precedence. Codex uses the same OpenAI supplements.
  The default shortlist hides the superseded `gpt-6-astra`; `all=true` includes
  it and explicit selection remains supported. GPT-6.1 Sol remains visible
  because GPT-6.2 Sol availability differs between endpoints and accounts.
- `[models.context_windows]` optionally maps quoted `PROVIDER/MODEL` keys to
  positive integer context windows in tokens. The configured provider key and
  canonical model ID select an override before any metadata request. Without
  an override, compaction uses `limit.context` from the shared model catalog.
  Missing or invalid model limits report the exact override key to configure.

## Protocols

- Providers build independent `LLMClient` objects. HTTP requests carry their
  complete LLM input. WebSocket clients own a connection and its continuation
  state. They send only new input after a successful matching response.
  Direct HTTP connections are reused. Proxy-routed HTTP requests preserve
  urllib proxy behavior and use one connection per request.
- Construction selects the protocol implementation once. General Anthropic
  providers use the Messages provider directly; OpenAI providers own one Chat
  or Responses client. The selected owner retains model settings and transport
  lifetime rather than forwarding through optional protocol clients.
- Provider objects own model listing. Callers ask each provider for model IDs;
  the provider may use a shared catalog source or connect to its own server.
  Qualified model references use the configured provider key before `/`.
- HTTP stream establishment uses the [shared transport retry policy](http.md).
- OpenAI Responses streams retry a transient `error` or `response.failed`
  event (`server_error`, `server_is_overloaded`, `rate_limit_exceeded`, or
  `service_unavailable_error`) when no response text has streamed. Each
  delay in `[http].retry_delays_seconds` permits one such retry. Any
  reasoning summary already shown is closed and retained. Failures after
  response text close the session's streamed `<response>` and are not retried
  because replay could duplicate an incomplete response.
- `openai-chat` calls a configured Chat Completions endpoint using identity
  encoded JSON and bearer authentication. It translates Clive conversation
  items, tools, calls, and call results to the Chat Completions wire format.
- Consecutive tool calls share one assistant message before their result
  messages. Preceding assistant text belongs to that same message, so inherited
  parallel-call history remains valid on Chat Completions endpoints.
- OpenAI Chat and Responses requests send the active reasoning effort. Runtime
  `/model` and `/effort` changes affect the next request without rebuilding the
  transport or changing provider configuration.
- Each request snapshots model and reasoning settings together under the owner's
  lock before returning its stream. API-key sources are read again for each
  request, and provider-limit queries return independent snapshots.
- Chat text, reasoning content, and tool-call arguments stream incrementally.
  The final response is normalized to Clive conversation items and usage.
  It preserves native finish reason and explicit refusal.
- Every protocol emits raw content events as `spec/providers/transcript.md`
  specifies. Sessions format Chat `reasoning_content` inside `<reasoning>`
  and `content` inside `<response>`; the first tool-call delta or `[DONE]`
  closes the open element. Clean calls consume raw text without escaping.
- An explicit token limit uses `max_completion_tokens` for modern Chat
  endpoints and `max_tokens` for verified legacy provider/host routes.
  Responses uses `max_output_tokens`. An absent effort omits the wire effort
  field rather than sending null.
- `openai-responses` uses the shared Responses API adapter with bearer
  authentication. HTTP requests use identity encoding except on verified
  OpenAI endpoints, which support zstd request bodies.
- The Responses adapter verifies that terminal output items match the completed
  response. It ignores `encrypted_content` differences on reasoning items
  because providers may re-encrypt the same opaque state between events, and
  preserves the value from `response.output_item.done` for replay.
- Ordinary `response.incomplete` events terminate with partial output, native
  status/details, and usage. They do not become missing-completion transport
  errors. Native structured-output constraints still reject incompletion.
- Chat Completions and Responses return `usage: None` when either token total
  is unavailable. Missing usage does not discard output or tool calls.
  Explicit zero totals remain valid usage.
- The OpenAI adapters normalize an omitted cache-read count to zero and discard
  `cache_write_tokens`, which OpenAI does not use.
- The Responses adapter sends `prompt_cache_retention` only when the
  provider supplies one. The built-in Meta provider supplies it and
  derives its `prompt_cache_key` from its stable request prefix instead
  of the session key, as `spec/providers/meta-subscription.md` describes;
  other general providers keep the session key and send no retention.
- `anthropic` uses the existing Messages API adapter with the general
  provider's identity, endpoint, headers, key, model, and token limit.
- General API-key providers report status but do not implement browser login or
  credential deletion.
- `clive --quotas` recognizes configured Z.ai and DeepSeek API endpoints. It
  uses the provider's existing API-key source to query Z.ai Coding Plan windows
  or DeepSeek balances. Other general providers remain listed with an
  unavailable quota status rather than receiving a billable model probe.

## Transport configuration

- Root `[transport]` settings reach foreground, secondary, utility, and subagent
  clients through the common provider factory.
- `mode = "auto"` prefers WebSockets when the selected protocol and endpoint
  support them. `http` disables WebSockets. `websocket` requires a successful
  WebSocket connection for capable providers. Unsupported protocols retain HTTP.
- `websocket_compression` defaults to true and offers `permessage-deflate`.
  Clive permits compressor history to persist between messages in both
  directions. The server may decline compression or require history resets.
- `websocket_compression_level` controls outgoing deflate compression, from 0
  through 9. It defaults to 4 and does not control the server's compressor.
- `http_compression` defaults to true. It retains each endpoint's supported
  request encoding rather than sending compressed bodies to unknown servers.
  Setting it false disables request compression and requests identity responses.
- `http_compression_level` controls supported zstd request compression, from
  -131072 through 22. It defaults to 4.
- `websocket_connect_timeout_seconds` and
  `websocket_close_timeout_seconds` default to 20 and 5 seconds. Both must be
  finite and positive. Stream reads retain the common HTTP socket timeout.
- `websocket_max_age_seconds` defaults to 3300 seconds and must be finite and
  positive. Expired connections are replaced before the next request.
- `websocket_max_message_bytes` defaults to 67108864 and requires a positive
  integer. The limit bounds each incoming WebSocket message.

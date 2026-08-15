# Anthropic API

Status: IMPLEMENTED

## Configuration and Authentication

- The top-level `provider` configuration key selects `codex` or `anthropic`.
  It defaults to `codex`.
- Anthropic API defaults live under `[anthropic]` in `clive/default.toml`.
  The section configures the Messages endpoint, model, and maximum output-token
  count.
- Anthropic authentication uses the `ANTHROPIC_API_KEY` environment variable.
  Clive never writes that key to configuration, logs, or session files.
- An Anthropic request without that environment variable fails visibly and
  tells the user which variable to set.

## Messages API

- Clive calls `POST /v1/messages` directly with Python's standard-library HTTP
  support. It sends identity-encoded JSON because Anthropic does not document
  support for zstd request bodies.
- Requests authenticate with `x-api-key` and send
  `anthropic-version: 2023-06-01`.
- Requests send the configured model, maximum output-token count, and unchanged
  system prompt. The system prompt has an ephemeral prompt-cache breakpoint.
- Clive translates user conversation items to Anthropic user messages,
  assistant conversation items to Anthropic assistant messages, and trusted
  Clive runtime items to Anthropic user messages.
- Requests send the complete ordered conversation plus the new user item and
  request a streamed response.
- Clive prints text deltas from `content_block_delta` events as they arrive.
  Ping and unknown event types do not alter the response.
- Clive finishes only on `message_stop`. Anthropic stream errors and incomplete
  streams fail visibly.
- The completed Anthropic message is normalized to Clive's provider-independent
  assistant conversation-item shape before it is logged or replayed.
- Usage includes non-cached, cache-read, and cache-creation input tokens.
  Clive reports their sum as total input tokens, cache reads as cached tokens,
  and cache creation as cache-write tokens.

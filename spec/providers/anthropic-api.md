# Anthropic API

Status: IMPLEMENTED

## Configuration and Authentication

- The top-level `provider` configuration key selects `codex` or `anthropic`.
  It defaults to `codex`.
- Every model client declares whether it supports tools. The Anthropic client
  does not; when tools are enabled in configuration, Clive prints a startup
  notice that tools are disabled for the provider and runs without them
  instead of failing or degrading silently.
- Anthropic API defaults live under `[anthropic]` in `clive/default.toml`.
  The section configures the Messages endpoint, model, and maximum output-token
  count.
- `[anthropic].authentication` selects `api_key` or `subscription` and defaults
  to `api_key`.
- API-key authentication uses the `ANTHROPIC_API_KEY` environment variable.
  Clive never writes that key to configuration, logs, or session files. A
  request without it fails visibly and tells the user which variable to set.
- Subscription authentication delegates login, logout, and status checks to
  the official Claude Code CLI. Clive does not read or store its OAuth tokens.
- Subscription requests use Meridian's local Anthropic-compatible endpoint.
  Clive reuses a healthy proxy at the configured endpoint or starts the
  configured Meridian command and stops that child process at exit.
- Every subscription request sends the Clive session ID in
  `x-session-affinity`, allowing Meridian to preserve its Agent SDK session.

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
- Every normalized item written to `conversation.jsonl` produces a `prefix.log`
  fragment, as the Session Records section of the shell interface specification
  requires, except for a synthetic background-compaction summary replacing
  history already present there. Anthropic extended thinking is not enabled, so
  no reasoning item arises here today; enabling it would record `<reasoning>`
  the same way.
- Usage includes non-cached, cache-read, and cache-creation input tokens.
  Clive reports their sum as total input tokens, cache reads as cached tokens,
  and cache creation as cache-write tokens.

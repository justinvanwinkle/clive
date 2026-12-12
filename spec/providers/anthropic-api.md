# Anthropic API

Status: IMPLEMENTED

## Configuration and Authentication

- The top-level `provider` configuration key selects `codex` or `anthropic`.
  It defaults to `codex`.
- Every model client declares whether it supports tools. The Anthropic client
  supports them for API-key, subscription, and general-provider connections.
- Messages adapters advertise cache upgrades by capability so configured
  Messages endpoints can use the same cache policy as the Anthropic provider.
- Anthropic API defaults live under `[anthropic]` in `clive/default.toml`.
  The section configures the Messages endpoint, model, and maximum output-token
  count.
- `[anthropic].authentication` selects `api_key` or `subscription` and defaults
  to `api_key`.
- API-key authentication uses the `ANTHROPIC_API_KEY` environment variable.
  Clive never writes that key to configuration, logs, or session files. A
  request without it fails visibly and tells the user which variable to set.
- Subscription authentication signs in to a Claude plan directly with
  Anthropic's OAuth flow and calls the Messages API with the resulting bearer
  token. Claude Code is never executed for requests, but the endpoint pairs
  the client version it sees with the requested model, so Clive runs the
  configured `[anthropic.oauth] claude_command` with `--version` on first
  use and presents `claude-cli/<version> (external, cli)` as its user agent.
  A missing command or unparseable output fails that request visibly.
  `[anthropic.oauth]` also holds the authorization and token URLs, redirect
  URI, client ID, scope, token request timeout, and proactive refresh margin.
  - `/login` builds a Proof Key for Code Exchange (PKCE) authorization URL,
    prints it, and opens it in the browser. Anthropic's console callback page
    displays a code of the form `code#state`; Clive prompts for that code on
    the session's own input reader and refuses to continue when the pasted
    state belongs to a different login. The PKCE verifier is sent as the
    `state` value, matching Claude Code's own flow. Clive exchanges the code
    at `api.anthropic.com/v1/oauth/token` with a JSON body and the same
    `claude-cli` user agent as API requests (Cloudflare rejects urllib's
    default agent, and the console host answers that agent with 404) and
    stores the access token,
    refresh token, and expiry in `$XDG_DATA_HOME/clive/claude-auth.json`
    (default `~/.local/share/clive/claude-auth.json`) with mode `0600` in a
    `0700` directory. Non-interactive sessions report that login is
    unavailable rather than blocking.
  - Before each request Clive refreshes the access token when it expires
    within `refresh_margin_seconds`. Refresh keeps the previous refresh token
    when the response omits a replacement. Login, refresh, and logout
    serialize within the process; concurrent requests share one refresh.
  - `/logout` deletes only Clive's stored Claude credentials. `/status` and
    `clive --quotas` use the same stored token for the read-only usage
    endpoint and never print it.
  - Subscription requests go to the configured Messages endpoint with the
    `beta=true` query and never send `x-api-key`. They carry the identity
    Claude Code 2.1.281 presents, captured from the CLI: `Authorization:
    Bearer`, an `anthropic-beta` list beginning `claude-code-20250219,
    oauth-2025-04-20`, `x-app: cli`,
    `anthropic-dangerous-direct-browser-access: true`, and the
    `claude-cli/<version> (external, cli)` user agent. The `system` array
    opens with a billing block
    `x-anthropic-billing-header: cc_version=<version>.def; cc_entrypoint=cli;`,
    then Claude Code's identity sentence, then Clive's system prompt, each
    as its own block with the prompt-cache breakpoint on the last. Without
    this identity the endpoint bills the request as a third-party app,
    which plans without extra usage reject with HTTP 400, and merging the
    identity sentence into the prompt block gets HTTP 429. Tool names
    travel unchanged. Everything else, including streaming, tool use,
    prompt caching, and structured output, follows the Messages API
    section below.
- Providers build independent `LLMClient` objects for foreground, secondary,
  and gate use. Subscription requests are self-contained.
- Client objects own their transport lifecycle. Reusing a transport connection
  does not add provider conversation state to a request.
- A client pools direct HTTP connections, drains completed response bodies
  before reuse, discards cancelled or failed connections, and closes idle
  connections at client shutdown. Proxy-routed requests retain urllib's proxy
  behavior and use one connection per request.
- HTTP stream establishment uses the [shared transport retry policy](http.md).

## Messages API

- Clive calls `POST /v1/messages` directly with Python's standard-library HTTP
  support. It sends identity-encoded JSON because Anthropic does not document
  support for zstd request bodies.
- API-key requests authenticate with `x-api-key`; subscription requests use
  the bearer token described above. Every request sends
  `anthropic-version` from `anthropic.api_version`. Subscription requests
  send `anthropic.beta` in order as a comma-separated `anthropic-beta`
  header, substituting `anthropic.oauth_beta` for each `{oauth_beta}` entry.
- Requests send the configured model, maximum output-token count, and unchanged
  system prompt. The system prompt has an ephemeral prompt-cache breakpoint.
- Explicit effort settings enable adaptive thinking on supported current
  models, with native effort in `output_config.effort`. `none` disables
  thinking when the selected model supports disabling it. Sonnet 5.5 instead
  uses `thinking.type = "between_tools"` with low native effort, preventing
  up-front thinking in tool-free calls. Opus 5.5 always thinks, so its lowest
  selection is low effort. Legacy extended
  thinking uses configured `[anthropic.thinking_budgets]` and clamps its token
  budget below `max_tokens`, rejecting limits below the API minimum.
  No explicit effort retains the existing default request behavior.
  Native JSON schema and effort fields coexist in `output_config`.
- Requests place prompt-cache breakpoints on the last tool definition, the
  system block, and one conversation block, within Anthropic's limit of four.
- The session tells the provider how many trailing request items are ephemeral.
  Triage reminders and background-job reminders are rebuilt for each request and
  never enter the conversation history, so a breakpoint on them would mark a
  prefix the next request cannot reuse. The conversation breakpoint therefore
  anchors on the last block preceding the ephemeral tail, searching backward
  from there for a user message. Providers that cannot honor the count do not
  receive it.
- After the configured idle delay, an Anthropic session re-sends its last
  request with `max_tokens` 1 and a one-hour cache TTL to upgrade the prompt
  cache. The probe reuses the instruction report and ephemeral-tail count of
  that request so the refreshed prefix matches what the next real turn sends.
- Clive translates user conversation items to Anthropic user messages,
  assistant conversation items to Anthropic assistant messages, and trusted
  Clive runtime items to Anthropic user messages.
- Clive translates tool definitions to Anthropic tool schemas. Assistant
  function calls become `tool_use` blocks, and function outputs become
  `tool_result` blocks in user messages. Within one user message every
  `tool_result` block precedes text and image blocks, whatever the journal
  order, because Anthropic matches `tool_use` ids only against the leading
  run of results; a runtime reminder journaled between two results of one
  call batch would otherwise orphan the later result. The prompt-cache
  anchor follows its block when a result moves ahead of it.
- A recorded function call whose arguments are not a JSON object, including
  arguments truncated by an interrupted response, replays as a `tool_use`
  block with empty input rather than failing the turn.
- Requests send the complete ordered conversation plus the new user item and
  request a streamed response.
- Clive prints text deltas from `content_block_delta` events as they arrive.
  Ping and unknown event types do not alter the response.
- The provider emits raw text/reasoning events and content boundaries as
  `spec/providers/transcript.md` specifies. Session formatting closes a text
  block's `<response>` at its `content_block_stop` or the next block start.
  The completed message keeps raw text.
- Clive assembles streamed `tool_use` input JSON and normalizes each completed
  tool call to the provider-independent function-call shape.
- Clive finishes only on `message_stop`. Anthropic stream errors and incomplete
  streams fail visibly.
- The completed Anthropic message is normalized to Clive's provider-independent
  assistant conversation-item shape before it is logged or replayed.
- Every normalized item written to `conversation.jsonl` produces a `prefix.log`
  fragment, as the Session Records section of the shell interface specification
  requires, except for a synthetic background-compaction summary replacing
  history already present there. Enabled thinking emits raw reasoning deltas
  that sessions format inside `<reasoning>`. Normalized reasoning items retain
  visible summaries plus original signed/redacted blocks in
  `anthropic_content`. Subsequent requests replay those blocks in their
  original order, including signatures required for tool continuation.
  Text-summary compaction keeps visible reasoning but excludes this replay
  metadata from its summary request. Live history retains the signed blocks
  until compaction replaces their conversation span.
- Usage includes non-cached, cache-read, and cache-creation input tokens.
  Clive reports their sum as total input tokens, cache reads as cached tokens,
  and cache creation as cache-write tokens.
- Completed responses preserve native `stop_reason`. If the stream does not
  report both input and output token counts, the response carries `usage: None`
  without losing completed text or tool calls. Reported zero counts are valid.

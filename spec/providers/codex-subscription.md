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
- Login ends when authorization succeeds, OpenAI returns an error, the user
  interrupts it, or five minutes pass.
- Clive exchanges the authorization code for access, refresh, and ID tokens.
- Clive derives the ChatGPT account ID from the returned ID or access token.
- Clive stores the access token, refresh token, account ID, and expiration time
  in `$XDG_DATA_HOME/clive/auth.json`. When `XDG_DATA_HOME` is unset, it uses
  `~/.local/share/clive/auth.json`.
- The credential directory and file are readable only by their owner.
- Clive refreshes an access token before making a request when it expires in
  less than 60 seconds. A successful refresh replaces the stored credentials.
- `/logout` deletes stored credentials.
- `/status` reports whether Clive is signed in. It never prints a token.

## Responses API

- Clive implements HTTP and server-sent event handling with Python's standard
  library. Core API functionality has no third-party runtime dependencies.
- Clive compresses Codex JSON request bodies with zstd level 4, advertises
  `Accept-Encoding: zstd`, and decompresses zstd response streams before SSE
  parsing.
- OAuth form requests remain identity-encoded because OpenAI's token endpoint
  rejects zstd request bodies. Clive advertises and decodes zstd OAuth
  responses.
- Clive sends ordinary shell input to the OpenAI Responses-compatible Codex
  endpoint using the `gpt-5.6-sol` model with medium reasoning effort.
- Requests use the OAuth bearer token and ChatGPT account ID and identify their
  origin as `clive`.
- Every request in one Clive session uses that session's 8-character ID as its
  Codex `session_id` header.
- Every request also sends that same stable session ID as `prompt_cache_key` to
  improve routing to matching GPT-5.6 prompt-cache entries.
- Requests do not ask the server to store responses.
- Requests send the system prompt in the top-level `instructions` field.
- Requests ask the model to produce automatic reasoning summaries. Clive
  displays and records summary deltas as they arrive, so the wait before the
  first response token is visible rather than silent.
- Clive prints response text deltas as they arrive and prints a newline when
  the response completes.
- Clive reads token and prompt-cache usage from the final `response.completed`
  event and records it separately from conversation history.
- `conversation.jsonl` stores one complete Responses API item per line. Clive
  appends each user and Clive message, then every item from `response.output`.
  Clive omits each output item's top-level `id`, as required for stateless Codex
  replay, and preserves every other field, including `call_id`, encrypted
  reasoning, status, and assistant phase data.
- Requests include encrypted reasoning content so stateless replay can preserve
  every model output item required by later turns.
- Every request sends the complete ordered item sequence from
  the active `conversation.jsonl` plus the new user item. Existing items within
  one active context generation are never edited, merged, split, normalized,
  or reordered, so prior user-message cache breakpoints remain structurally
  identical. Background compaction may atomically roll that file to a numbered
  archive and begin a new self-contained generation with a synthetic summary.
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

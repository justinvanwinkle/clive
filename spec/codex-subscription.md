# Codex Subscription

Status: IMPLEMENTED

## Authentication

- Codex API and OAuth defaults live under `[codex]` and `[codex.oauth]` in
  `clive/default.toml`. The merged `[codex]` section is passed to the Codex
  adapter, and only its `[oauth]` subsection is passed to authentication.
- `login` starts OpenAI's browser authorization flow with Proof Key for Code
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
- `logout` deletes stored credentials.
- `status` reports whether Clive is signed in. It never prints a token.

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
- Clive prints response text deltas as they arrive and prints a newline when
  the response completes.
- Clive reads token and prompt-cache usage from the final `response.completed`
  event so verbose sessions can record it separately from conversation history.
- Before each request, Clive prefixes a legal XML `<user>` fragment containing
  the new input with the exact contents of the session's `prefix.log`. The
  resulting input starts byte-for-byte with all preceding conversation
  fragments.
- `prefix.log` contains the UTF-8 XML-fragment stream without normalization or
  terminal color escapes. Clive appends the `<user>` fragment before requesting
  a response and appends each model XML delta as received. It also appends XML
  `<clive>` context messages. Shell command text and output and fixed provider
  instructions are not part of the conversation log.
- If no credentials exist, ordinary input tells the user to run `login` and
  makes no API request.
- HTTP failures and malformed event streams fail visibly; Clive does not
  replace them with plausible model output.

## Compatibility Boundary

The Codex subscription endpoint is used by OpenAI's Codex client but is not a
documented third-party API contract. All endpoint-specific URLs, headers, and
OAuth details remain isolated in the Codex adapter so they can change without
altering the shell or generic Responses client.

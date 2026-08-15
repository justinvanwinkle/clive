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
- Clive sends ordinary shell input to the OpenAI Responses-compatible Codex
  endpoint using the `gpt-5.4` model.
- Requests use the OAuth bearer token and ChatGPT account ID and identify their
  origin as `clive`.
- Requests do not ask the server to store responses.
- Clive prints response text deltas as they arrive and prints a newline when
  the response completes.
- Before each request, Clive prefixes the new user input with the exact contents
  of the session's `prefix.log`. The resulting input therefore starts
  byte-for-byte with every preceding user input and model response.
- `prefix.log` contains UTF-8 bytes without inserted labels, separators,
  newlines, normalization, or terminal color escapes. Clive appends ordinary
  user input before requesting a response and appends each model text delta as
  received. Shell commands and fixed provider instructions are not part of the
  conversation log.
- If no credentials exist, ordinary input tells the user to run `login` and
  makes no API request.
- HTTP failures and malformed event streams fail visibly; Clive does not
  replace them with plausible model output.

## Compatibility Boundary

The Codex subscription endpoint is used by OpenAI's Codex client but is not a
documented third-party API contract. All endpoint-specific URLs, headers, and
OAuth details remain isolated in the Codex adapter so they can change without
altering the shell or generic Responses client.

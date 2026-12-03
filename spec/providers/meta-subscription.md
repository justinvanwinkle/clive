# Meta Subscription

Status: IMPLEMENTED

## Configuration

- Meta defaults live under `[meta]` and `[meta.oauth]` in
  `clive/default.toml`. `provider = "meta"`, `--model meta/MODEL`, and
  `ai.secondary` entries select it. The default model is
  `muse-wonder-full-1.0` and the default reasoning effort is `high`.
- `[meta] authentication` is `subscription` (the default) or `api_key`.
  Subscription mode never falls back to a developer API key, and `api_key`
  mode never uses stored login credentials. `api_key` mode reads
  `META_API_KEY`, then `META_MODEL_API_KEY`, and is metered billing.
- An explicit `[providers.meta]` general provider takes precedence over the
  built-in provider, preserving configurations that predate it. Removing
  that section selects the built-in subscription provider.
- Requests use the OpenAI Responses adapter with identity encoding against
  `[meta] endpoint`, which defaults to `https://api.meta.ai/v1/responses`.
  Stream retries and transcript escaping behave as the general provider
  specification describes.
- Meta prefix caching is automatic and needs no opt-in. Requests send
  `prompt_cache_retention` from `[meta] prompt_cache_retention`, which
  defaults to `24h`, requesting retention for up to 24 hours instead of
  the in-memory default; only `in_memory` and `24h` are accepted. This
  is a server-side hint; eviction may happen earlier. Usage reports reads in
  `input_tokens_details.cached_tokens`, which Clive records as cached
  input tokens. Meta does not report a separate cache-write count.
- Meta requests do not send the per-session cache key other Responses
  providers use. Meta treats `prompt_cache_key` as routing for a shared
  prefix and states that a unique value per session lowers the hit rate,
  so Clive derives the Meta key from the model, packaged system prompt,
  and tool schemas. Runtime instruction snapshots are excluded from the
  key because they contain unique baseline identifiers, but are still sent
  unchanged: Meta checks the actual leading tokens for cache reuse.
  Sessions sharing the packaged prompt and tools share routing even when
  their later instructions or history diverge. Meta requests likewise omit
  the `session-id` affinity header, which Meta does not document.
  A general `[providers.meta]` override also receives this routing key,
  including with `openai-chat`; retention is sent only on Responses.
  Meta's cache controls are documented at
  <https://dev.meta.ai/docs/prompt-caching>.
- The default aliases `wonder` and `wonder-full` select
  `meta/muse-wonder-1.0` and `meta/muse-wonder-full-1.0`.
- Model listing asks the account's own server: when Meta credentials exist,
  the built-in provider lists `GET {endpoint base}/models` with the current
  Models API key, so account-only models such as `muse-wonder-full-1.0`
  appear even before the shared catalog carries them. Without credentials,
  or when the stored sign-in has expired, listing falls back to the shared
  catalog. Non-agent Meta families (`muse-image-`, `muse-voice-`, `sam-`)
  stay suppressed from the default shortlist and remain visible with
  `--all`.

## Authentication

- `/login` starts the Meta account device-code flow used by Muse Code:
  Clive posts the configured client ID to
  `https://auth.meta.com/oidc/device/authorization/`, asks the user to visit
  the returned verification URL, and polls
  `https://auth.meta.com/oidc/device/token/` with the device-code grant
  until approval, denial, expiry, or the login timeout. No client secret or
  scope is sent; the client registration decides the granted scopes.
- The account token alone cannot call the Models API. Clive exchanges it by
  posting an empty JSON object to `[meta.oauth] mint_url`
  (`https://api.meta.ai/muse-code/key`) with the account token as the Bearer
  credential. The response carries a Models API key scoped to the Meta
  account, its base URL, payment state, and subscription usage. Models
  available to that key follow the account's subscription, so they can
  include models, such as `muse-wonder-full-1.0`, that a `dev.meta.ai`
  developer key cannot use.
- Login succeeds only after a mint returns a usable key, so a login that the
  Models API would reject fails at `/login` with the returned payment or
  onboarding action instead of failing on the first model request.
- Clive stores the account access token, a refresh token when the grant
  issues one, its expiry when known, the minted key, the minted base URL,
  and the subscription-active flag in `$XDG_DATA_HOME/clive/meta-auth.json`
  (falling back to `~/.local/share/clive/meta-auth.json`), readable only by
  their owner. `/status` reports sign-in state without printing a token.
- Each Clive process mints once, on its first Meta request, and reuses the
  key for later requests in that process. A fresh mint replaces the stored
  key, so a key revoked or rotated outside Clive heals on the next start.
  Concurrent processes serialize minting on the credential file lock.
- When the account token's known expiry falls inside the refresh margin and
  a refresh token is stored, Clive refreshes it before minting and persists
  any rotated refresh token. An opaque token with unknown expiry is sent to
  the mint endpoint as stored; a `401` from minting raises a sign-in error
  telling the user to run `/login` again.
- Billing is `subscription` while the mint response reports an active
  subscription and `metered` when the account instead pays per use.
- `/logout` deletes the stored Meta credentials. It does not revoke the
  minted key on the server, because that key belongs to the Meta account
  and other signed-in clients may still be using it.

## Quotas

- `clive --quotas` mints once and reports the short subscription window and
  the weekly window from the response's `subs_usage`, with the subscription
  tier as the plan. API-key authentication reports quotas as unavailable
  without making a request.

## Compatibility Boundary

The device client ID, mint endpoint, and mint response are Muse Code's
login contract, verified against the installed Muse Code 1.4.6 binary and
the live endpoints; Meta does not document them as a third-party API. They
remain isolated in `clive/providers/meta_auth.py` and `[meta.oauth]`
configuration so they can change without altering the generic Responses
client.

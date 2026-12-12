# Quota observations and projections

Quota checks use `quotas.agy_api_version` for all Cloud Code requests and
`quotas.xai_api_version` for xAI billing. Only the version segment of each
URL is configurable. Anthropic usage and reset-credit requests send
`anthropic.oauth_beta` in the `anthropic-beta` header.

Provider adapters identify each allowance independently of its display label.
The identity is scoped to the configured provider and includes the provider's
allowance slot or scope. Allowances with identical display labels do not share
history. A fixed duration comes from provider data or the provider's defined
window, in seconds; an unknown or calendar duration stays unknown. This keeps
sorting, elapsed-time markers, and projections independent of display wording.

An observation carries used percentage points, allowance capacity in the same
unit, and its reset timestamps. A single allowance has capacity 100. Gemini
aggregates sum percentage points and capacities across accounts. Its earliest
reset remains the headline reset; its individual reset times place bar markers
and feed the projection. Changing the aggregate capacity starts a new baseline
because the old and new totals are not directly comparable.

The quota report uses the same projection that is persisted for that
observation, including its risk classification. If history is unavailable,
project without it. Timing, retention, and presentation are described in the
[quota command contract](shell-interface.md#session-behavior). The CLI JSON
output retains its existing fields and units.

History is saved by provider and allowance identity. A legacy label-keyed
series is adopted when it matches exactly one observed allowance's legacy
label in that provider, before an identified series is created. Ambiguous or
unmatched legacy series remain on disk and are not used for projections.
Legacy single-sample records are accepted, and a record without a capacity is
interpreted as a single allowance. A known duration change starts a new
baseline; legacy records with no duration do not establish a change.
Observations without a stable allowance identity or valid reset appear in
the report but do not supply historical samples.

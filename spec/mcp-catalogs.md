# MCP catalogs and deferred documentation

Status: IMPLEMENTED

When a server omits a tool's input schema, live discovery treats it as an
unconstrained object, matching direct tool advertisement. An explicit schema
must be an object. The normalized schema participates in the catalog revision.

## Protocol versions

Clive sends `mcp.protocol_version` in the `initialize` request for local and
remote servers and in the `MCP-Protocol-Version` header for HTTP requests.
The local OpenAI subscription adapter reports `mcp.openai.protocol_version`
in its `initialize` response, independently of the client setting.

## Ownership

`McpService` owns the fixed model-facing MCP interface, a `McpConnections`
transport owner, and one `McpCatalogCache` per enabled server. The transport
retains connection, authentication, protocol, cancellation, and shutdown
responsibilities. `McpCatalogSummarizer` produces brief descriptions using an
independent configured utility client. `UtilityClient` bounds streaming and
retry waits through request cancellation and a total utility deadline.
`UtilityClientFactory` shares one provider authentication owner across catalog
summaries while constructing an independent transport for each request.
The summarizer owns each response generator and closes it before leaving the
client context on completion, cancellation, or failure. A cancelled summary
therefore releases its provider stream and joins its deadline timer during
request cleanup, even when the response is suspended between deltas.

The service exposes only `mcp_help`, `mcp_call`, and `mcp_status` as native
model tools. Borrowed catalog snapshots share those operations without owning
their connections. Closing a child never closes the root's service.

The user-facing `/mcp` command reconnects or authenticates one selected server
through the root service. Existing children share the replacement connection.
The transport publishes a connection and its callable catalog together
after discovery, without waiting for brief descriptions. A replacement does
not wait for an earlier generation's enrichment. An invocation retains the
connection whose catalog it validated. Replacement cancels that connection
instead of dispatching the invocation to a new, unvalidated connection. No calls
are replayed. The fixed native tools and startup index remain unchanged.

## Startup prefix

Before connections start, the service builds its help description from cached
tool identifiers and brief descriptions. It never includes full remote schemas
in native tool definitions. A server without a cached catalog gets a short
notice that its tool index is unavailable. This states configuration, not
readiness. After discovery populates the cache, a new session includes the
index; help in the current session still requires an exact tool identifier.

The index and native definitions remain fixed as servers connect, fail, or
change their catalogs. A root session stores its index in `mcp-index.txt` and
restores the same text on resume. New sessions use the latest cached index.
Documentation and invocation results append normally to conversation history.
This contract concerns MCP advertisement; compaction and other instruction
management retain their existing behavior.

## Persistent cache

Catalog files live under the managed cache root's `mcp-catalogs` directory.
Identity includes the server identifier and configuration; local servers also
include their resolved working directory. Only the identity hash is persisted,
not raw configuration or authentication credentials. Files contain the complete
raw tool definitions, matching brief descriptions, catalog revision, and the
last successful fetch timestamp. Writes use private temporary files and atomic
replacement. Invalid or unreadable cache data is logged and treated as absent.

Every successful startup discovery refreshes its server's cache. A refresh
compares canonical definitions, ignoring tool-list order and JSON object-key
order. Unchanged catalogs reuse their descriptions and update freshness without
an LLM request. Changed nonempty catalogs request a new brief index from the
utility model. An empty catalog needs no model. Descriptions target 5-10 tokens
per tool; exact model-token counts are not enforced. Output must cover exactly
the returned tool identifiers with nonempty printable strings of at most 80
characters. The response schema and local validation both enforce the bound.

Definitions and descriptions publish together. Fetch, summary, validation, or
write failure preserves the previous complete pair. Refreshes for the same
connection generation coalesce; waiting callers have bounded, cancellable waits.
Separate server catalogs do not share a refresh lock. Separate processes may
refresh independently; atomic replacement prevents partially written reads.
Only the current connection generation may publish enriched
documentation. An obsolete refresh cannot replace the current cache or catalog
error, even if its utility request finishes after the replacement connects.

## Model interface

`mcp_help` accepts a nonempty `requests` array. Each selection requires both
`server` and `tool`. A single call may select tools across integrations, but
server-only selections are rejected before any documentation is fetched.
Each selection returns only that tool's complete cached definition, including
`inputSchema` and description. Results include catalog revision and fetch time.
Each selected server is refreshed at most once within that help batch.

Fresh cached documentation needs no network request unless discovery has
already reported a different revision. Older entries refresh before help
returns. If refresh fails, help returns cached documentation with an explicit
error and stale marker when available; otherwise it returns an error for that
selection. One unavailable server does not discard successful selections.

`mcp_call` accepts `server`, `tool`, `revision`, and an `arguments` object.
Use the revision returned by help. Calls check the complete live catalog
revision, not the state of brief descriptions. If matching documentation has
aged past its freshness interval, calls check live definitions again without
waiting for enrichment. Unavailable servers, unknown tools, and stale revisions
are rejected before dispatch. The envelope is validated locally; the MCP server
validates its full argument schema. Nested domain arguments are forwarded
unchanged, including fields also used by Clive's outer envelope. Calls are never
replayed after a failure. Existing output, filtering, expectations, and
background execution apply to the fixed interface.

The MCP result's `isError` flag, not the returned content, determines whether
the remote call failed. Clive retains that status separately from the result
text. Successful results can contain error fields or error-like prose and
still pass through requested filters. Actual failures bypass filters so the
model sees the original failure.

Terminal display does not dump successful MCP documentation or remote result
bodies. `mcp_help` shows the selected server/tool identifiers. It shows errors
and stale-documentation warnings before successful selections. Summaries use
at most three rows of 120 characters each, followed by an omitted-results
notice when needed and a full-context link to the session journal.
`mcp_call` shows the server/tool identifier and the full-context link instead
of remote JSON, patches, or prose. `mcp_status` shows each server's name,
connection status, and actionable errors in human-readable form. It never dumps
the JSON response, server metadata, icons, or encoded payloads to the terminal.
Failures use human-readable errors, not raw structured responses. Command-output
artifacts retain their byte-exact presentation. The model and the audit journal
retain complete results. Replay displays the same compact summaries as the live
terminal.

An unavailable server rejects calls before remote tool dispatch. The error
includes the server's status and identifies its recorded connection failure
as a previous failure, not a timeout of the current call. The error explicitly
states that no tool call was dispatched. Status reports retain the original
connection error for diagnosis.

MCP text results decode complete OpenAI `cite` markers into readable bracketed
references before output artifacts are created. Reference identifiers, labels,
and URLs remain available, for example `[14: the documentation]` or
`[54: https://example.test; example.test]`. Multiple source identifiers appear
as `[turn0search0, turn1search2]`. Other Unicode, unknown marker types, and
incomplete markers remain unchanged. Stored command-output bytes are replayed
unchanged; citation decoding does not run on command output or artifact replay.

`mcp_status` retains connection status and tool counts, with catalog errors
reported separately. A summary failure does not discard an otherwise connected
transport. It cannot make mismatched old documentation safe to invoke.

## Configuration

All settings support user and project overrides:

```toml
[mcp.catalog]
freshness_seconds = 3600.0
timeout_seconds = 60.0

[mcp.utility]
provider = "codex"
model = "gpt-6-luna"
reasoning_effort = "low"
timeout_seconds = 60.0
```

Durations must be finite positive floats. The utility provider must be
configured, and provider/model/effort selections must be nonempty. The utility
client has no user/project instructions or tools. Its prompt treats catalog
content as untrusted data. Model or credential errors remain catalog errors;
there is no silent fallback to the main conversation model.

Connection readiness checks, including `/doctor`, wait only for MCP
transport discovery. `--install-tools` explicitly waits for the initial catalog
enrichment as well so the next session can use the populated cache.

## OpenAI subscription tools

When Clive has Codex subscription credentials, every session adds two MCP
servers independently of the conversation provider. `openai_apps` connects to
the ChatGPT apps Streamable HTTP endpoint and advertises the tools actually
returned by its `tools/list`. `openai_tools` is a bundled stdio adapter for
Codex's separate image-generation/editing and `web.run` HTTP services. The
apps catalog does not supply either of those tools. Neither server is added
when there are no Codex subscription credentials; API keys never enable them.
Invalid saved Codex credentials disable these two servers without stopping
unrelated MCP servers or the interactive session.

The apps connection uses the current Codex bearer token and account ID on
every request, including catalog discovery, without copying tokens into MCP
configuration or falling back to MCP OAuth. The local adapter refreshes its
own Codex credentials before calls. Both pin the initial account identity;
after sign-out or account change, existing calls fail rather than using a
different account. Rejected calls are not replayed. A new Clive session
discovers the newly configured account. The catalog cache is scoped to the
account identity and inaccessible after sign-out. An already recorded help
index remains historical conversation context; it does not authorize calls.

The bundled image tool accepts a prompt and optional image references by
absolute path or data URL, sends an Images API generation or edit request,
and returns the image as MCP image content. It does not support selecting
recent conversation images because a separate MCP process has no conversation
history. The bundled `web.run` tool sends a standalone search request with
the current configured Codex model and a per-server search session identity.
Its backend request omits conversation input for the same reason. Account
entitlement and endpoint acceptance are determined by OpenAI's response.

Image result bytes are validated and stored in private session files before
the tool output is recorded. Model follow-up receives image content, while
terminal output and journal text carry a compact artifact reference rather
than base64 data. A provider without compatible image tool outputs must report
an explicit failure, not silently treat the encoded bytes as prose.

`[mcp.openai]` configures the apps URL and bounded call timeout; the local
adapter uses `[codex]` for its endpoint, model, and originator. A new session
is required to advertise a newly logged-in account's tools because the MCP
model-facing catalog index is fixed for each conversation.

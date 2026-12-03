# Configuration snapshots

Clive merges packaged defaults, user configuration, and workspace overrides in
that order. Packaged defaults are the authority for ordinary settings;
validation also handles dynamic sections such as configured providers and MCP
servers. Unknown settings and invalid values are rejected before use.

[`clive.configuration`](../clive/configuration.py) owns discovery, merging,
validation, and snapshots. The CLI requests a snapshot; it does not implement
the rules for reading or interpreting the files. Loading configuration does
not construct provider clients, start tools, or initialize the terminal, so
the same configuration rules apply to interactive and non-interactive commands.

Each configuration read exposes a detached snapshot of the merged settings.
Later file reloads or changes to exported collections cannot change that
snapshot. Consumers that need a mutable settings tree receive an independent
copy.

Model arguments select a provider and model for the requested operation without
changing the configuration snapshot. The session records the actual selection
in its AI registry. An [MCP catalog utility](mcp-catalogs.md) applies its own
transport timeout when constructing its client; it does not change the
session's transport settings.

[Subagents](subagents.md) borrow MCP routes only from the root. A read-only
subagent neither borrows those routes nor constructs a private service, so its
access policy cannot start configured external processes as a side effect.

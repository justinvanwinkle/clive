# Model exchange

A model exchange prepares one snapshot of the input items, tool definitions,
instruction report, and response options before generation. The snapshot counts
all temporary items actually sent, including background notices. Fork capture,
compaction accounting, and cache maintenance refer to the same preparation so
that none of those operations has to reconstruct the original request.

An idle cache probe uses the snapshot belonging to the active model selection.
Switching model or reasoning effort invalidates that snapshot rather than
replaying it under different settings. The probe omits response formatting and
applies the provider's cache-maintenance options. It does not extend history or
notify children.

Interactive exchanges, clean calls, compaction, idle cache probes, model
health checks, and MCP catalog summaries use one provider stream consumer.
It advances and closes the stream, returns the completed response, and checks
cancellation before delivering events. Presentation and request deadlines
belong to the callers.
An event received after cancellation is not journaled or displayed.

PLANNED: A session runtime owns the resource lifetime across interactive and
headless execution. Frontends supply input and output; they do not construct a
second session.

# Command artifacts

The artifact owner coordinates content with its producer-declared provenance.
Consumers decide how to present an artifact, not whether those bytes are safe
to treat as terminal output.

## Capture and replay

One artifact capture supplies the metadata and bytes used by file
reads, raw replay, expectation evaluation, and query diagnostics. A consumer
can request only a bounded prefix or tail. A binary descriptor needs file size
and metadata, not a payload read.

Capture checks provenance again before returning bytes from a typed
artifact. If provenance changes or the file is replaced during capture, the
captured bytes lose their declared kind. Raw replay shows a reference instead
of emitting those bytes; text-only diagnostics and inline clipboard text omit
them. A file inspection can still expose an unknown artifact without granting
terminal provenance.
Appending to a live terminal stream does not invalidate the captured prefix.

Raw transcript paths are relative to their session and cannot leave it.
The artifact owner captures the recorded byte prefix and determines
whether more bytes exist. The renderer supplies the display-only truncation
marker. Capture does not decode or transform the bytes.

## Publication and editing

The artifact owner recognizes artifact paths, including child and
saved-session output paths, and identifies all path aliases that an edit must
guard. Before an edit changes artifact bytes, it invalidates their provenance.
The invalidation marker prevents a later producer from reclassifying the
edited content as terminal output.

Streamed text producers claim the reservation, publish binary
metadata before streaming, and publish text metadata only after strict UTF-8
validation. Their subprocess code writes bytes but does not sequence these
provenance transitions.

A query on an in-memory value removes its temporary output only after it
captures a complete, unchanged UTF-8 result within the configured byte limit.
The artifact remains available when the result is too large, malformed, or
its provenance changes.

The on-disk format and producer claims are specified in
[Shell Interface](shell-interface.md). Ordinary workspace files have no
artifact provenance; this does not turn them into unknown artifacts.

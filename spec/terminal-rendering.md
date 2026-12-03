# Terminal rendering

The terminal renderer is the single writer for the interactive display.
See [Shell Interface](shell-interface.md) for user commands and session records.

## Submission acknowledgment

Pressing Enter in the interactive session returns a distinct
submission, even when its text matches another submission. The pending display
retains that identity until the session commits or discards it. Acknowledging
a submission affects only that submission, not any earlier queued input or
the active draft. This lets an immediately handled control command appear
while ordinary input is still queued. Standalone input commits on Enter.

## Cursor ownership

The screen mirror interprets the terminal bytes and owns the live
output cursor, including delayed wrap. Overlay redraw saves the output
column before drawing the editor and restores it when removing the overlay.
The renderer may realize a pending wrap with a newline before drawing an
overlay so the editor does not overwrite the final cell of the response.
An immediately following authored newline completes that same line, rather
than adding a blank one. The renderer does not apply this rule to native
command bytes.

The screen mirror tracks the terminal sequences it recognizes. It is not a
query of terminal state or a full terminal emulator. Raw command output is
still written and replayed byte-for-byte; the plain-text projection is a
separate representation for consumers that do not display terminal controls.
Both projections share an incremental UTF-8 and terminal sequence decoder.
They apply the decoded operations to different storage: a bounded, styled
viewport for the mirror and unbounded text lines for command summaries.

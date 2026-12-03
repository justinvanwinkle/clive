# Provider Transcript Stream

Status: IMPLEMENTED

Provider `stream_response` generators yield structured raw-content events.
Session rendering uses `clive/providers/transcript.py` to turn those events
into XML text. The session appends that text to `prefix.log` and feeds it to
the terminal filter. Clean calls consume raw events without XML formatting.

## Stream Contract

The adapter translates its terminal event into the response's
`outcome`: `completed`, `incomplete`, `refused`, `failed`, or `tool_calls`.
Callers use this outcome, not vendor termination fields. The output items still
preserve what the adapter needs for exact conversation replay. A transport or
protocol failure may raise rather than return a terminal response.

- Every provider uses one `ContentEvents` owner per request attempt. Events
  are `{"type": "text", "text": RAW}`, `{"type": "reasoning", "text": RAW}`,
  or `{"type": "content_end"}`. Boundaries preserve message, reasoning, tool,
  and output-item transitions. Empty deltas emit nothing. Generator completion
  still returns the normalized response dictionary.
- Responses reconnects also emit `{"type": "notice", "text": RAW}` to mark
  an unfinished attempt as discarded. This application status closes any open
  content element and renders as a separate escaped `clive` element. It does
  not become model text or conversation history. Clean calls report the notice
  on stderr. Buffered JSON output discards text from the failed attempt.
  Streaming text calls can retry before any text reaches stdout. After text
  reaches stdout, a retry notice fails the call rather than concatenating a
  replacement answer onto text already consumed by a pipe.
- The session owns one `TranscriptWriter` for the streamed response. A
  response text delta becomes escaped text. `<response>` precedes
  the first text delta of a message, and `</response>` plus a newline follows
  when the message's text ends: at the next reasoning block, tool call, output
  item boundary, completion, or failure.
- A reasoning delta is yielded the same way inside `<reasoning>`, closed by
  `</reasoning>` plus a newline. At most one of the two elements is open at a
  time; opening one closes the other.
- Escaping replaces `&`, `<`, and `>` with entities. Before escaping, every
  character outside the XML 1.0 character range, including C0 control
  characters other than tab, newline, and carriage return, lone surrogates,
  U+FFFE, and U+FFFF, becomes U+FFFD. The terminal therefore never receives a
  raw control sequence from model text, and expat never rejects the stream.
- Empty deltas yield nothing and do not open an element.
- Completed output items, which become `conversation.jsonl` items, keep the
  raw model text. The model's own history is Markdown, never escaped XML.
- A provider emits a content boundary before propagating a request failure.
  The session also closes its open element on cancellation or failure, so
  `prefix.log` does not keep an unclosed element. A generator closed by its
  consumer cannot yield; it closes silently and the session owns final XML
  closure. Cancellation before the first displayed event emits no orphan
  closing tag. Raw clean-call output never passes through XML sanitization.

# Provider Request Recording

Status: IMPLEMENTED

## Purpose

A prompt cache only pays while a request repeats the leading bytes of the
previous request on the same transport. Usage counts report how much was
reused but not which block ended the reusable prefix. Recording names that
block directly.

## Configuration

- `debug.record_requests` enables recording. It is disabled by default.
- `debug.record_bodies` additionally writes each exact request payload.
  Bodies are as large as the requests themselves.

## Output

- Recording writes to `<session>/debug/`. The session directory already
  exists; the recorder creates `debug/` and, when bodies are enabled,
  `debug/bodies/`.
- `debug/requests.jsonl` holds one JSON object per outbound request, in send
  order, with a session-wide `sequence` starting at 1.
- Each entry reports `transport`, `model`, `chunks`, `chars`,
  `previous_chunks`, `stable_chunks`, `stable_chars`, `first_change`,
  `breakpoints`, `headers`, and per-chunk `digests`.
- With bodies enabled, each entry carries `body`, a session-relative path to
  `debug/bodies/NNNNNN.json` containing the exact payload sent.

## Chunking and Comparison

- A payload is walked in serialization order and split at each scalar leaf.
  Every chunk records its slash-joined path, character count, and a truncated
  SHA-256 digest.
- Each request is compared against the previous request on the same
  transport. `stable_chunks` and `stable_chars` measure the identical leading
  run; `first_change` names the path of the first differing chunk, or is null
  when the shorter request is a prefix of the longer one.
- Transports are compared independently, so a request from one AI or provider
  does not become the baseline for another.
- `breakpoints` lists the path of every object carrying `cache_control`, so a
  breakpoint can be located relative to `first_change`.

## Transports

- Shared HTTP streaming records once per call rather than once per retry,
  because a retry resends the same bytes.
- The Claude subscription transport records the composed system prompt and
  message blocks alongside the flattened prompt the CLI receives, so a changed
  block remains locatable after flattening.

## Safety

- Credential-bearing headers are replaced with a redaction note reporting the
  original value's length. Payloads are recorded verbatim and may contain
  conversation content; review before sharing a session directory.
- Recording failures are logged and do not interrupt the turn.

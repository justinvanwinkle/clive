# Shared Test Setup

Status: IMPLEMENTED

Shared test setup supplies ordinary construction defaults and owns resource
cleanup. Test inputs, expected results, protocol handlers, and intentionally
unusual limits remain visible in the individual tests. Mutable resources are
function-scoped; fixtures do not share live servers or histories between tests.

## Running Tests

The `dev` dependency group includes `pytest-xdist`; `uv sync` installs it.
Pytest defaults to four worker processes through `addopts = "-n 4"` in
`pyproject.toml`. Command-line options can override the worker count:

```sh
uv run pytest
uv run pytest -n auto
uv run pytest -n 4
uv run pytest -n 0
```

`-n auto` selects the worker count from available CPUs, `-n 4` uses four
worker processes, and `-n 0` disables distribution. Use serial execution for
`--pdb` or live output with `-s`, which xdist does not forward from workers.
Each worker collects the same suite; collection must have deterministic order.
Tests must isolate writable files in temporary directories and use ephemeral
ports rather than sharing fixed paths or ports between workers.

## Built-in Tool Server

`tests/tool_server.py` exposes the plain `make_builtin_server` function. Callers
supply the workspace and undo manager, optionally supply the output directory,
and override named server options. Each call creates a fresh server without
replacing caller-owned paths or managers. Restart tests explicitly reuse their
persisted directories and choose whether to recreate the undo manager.

## Conversation History

`tests/session/conftest.py` exposes `make_history(path)` and an empty `history`
fixture in the test's temporary directory. Each opened store is registered for
cleanup before constructing its conversation wrapper, so construction errors
and assertion failures still close it. Tests may explicitly close and reopen a
path when persistence is the behavior under test; final cleanup is idempotent.

## Loopback HTTP Server

Provider tests use one loopback server context manager, `running_server`.
Protocol-specific fixtures enter it directly; there is no separate factory
fixture or second cleanup registry. Each context binds an ephemeral local port,
serves the caller's handler, and closes its socket and joins its serving and
request threads at context exit.
The caller supplies a cleanup timeout. Failure to finish request handlers is a
test failure, not silently abandoned background work.

Handlers and client contexts remain local to protocol tests. Stalled handlers
must be released before server cleanup, including when the test body raises.
Request data passed between handler and test threads uses synchronization.

## Fake Language Server

`tests/modes/fake_lsp_server.py` owns its launch arguments and JSON-lines
journal format through plain `fake_lsp_command` and `read_journal` helpers.
Building a command does not start a process or create a journal. Callers supply
journal paths explicitly, including separate paths for simultaneous servers and
reused paths for restart tests. Language-specific construction, timeout choices,
and mode lifetimes remain local to their tests.

## Terminal Frame Checks

Frame-controlled PTY tests wait for a completed synchronized-output frame
with the expected text, full-row backgrounds, and cursor position. They do
not infer frame completion from a fixed quiet interval. Every intermediate
frame in the two-turn and character-stream scenarios remains checked.

The long-shell-output editing test gates output after row five with a
temporary FIFO. It releases the remaining 35 rows only after the draft is
visible, retaining scrolling and editor checks without sleep-paced output.
The shell's FIFO read has a timeout so a failed test cannot leave it waiting
indefinitely. Real paste sizes and startup-timeout margins remain unchanged.

The five-message tool-interleaving scenario injects one real renderer into
the session and its fake tool. Tool progress must use that renderer rather
than write directly to the PTY, where it could race strip redraws. This test
uses a zero quiet period to exercise the visible strip without a timed wait;
separate indicator tests cover hiding, the quiet-period boundary, renewed
activity, and ending/restarting a wait using explicit clock values.
The final layout check waits until the strip has been removed and the draft
is directly below the response, not merely until response text is visible.

Carpet optimization tests compare mode selection, exact coefficients, and
rendered rows against the original quadrature at narrow and ordinary terminal
widths and several phases. Packet samples are computed once per construction
and reused across modes; sampling and summation order remain unchanged.

## Large Paste Checks

Content-import tests check compact in-place markers, resolved submission paths,
native-image wire formats, typed binary reads, and lossless file snapshots.
Live Wayland checks are opt-in and serial:

```sh
CLIVE_TEST_NATIVE_CLIPBOARD=1 uv run pytest -n 0 tests/terminal/test_native_clipboard.py
```

The native tests read the desktop clipboard and exercise Ctrl-V in a real Clive
PTY. Their temporary copies of clipboard content are removed after the test.
Setting `CLIVE_TEST_CLIPBOARD_WRITE=1` additionally permits copy round trips;
these restore the original clipboard and skip multi-format clipboards that
cannot be restored faithfully. Do not copy other content during the write test.
Default test runs never read or change the user's clipboard.

The real-PTY paste test retains its 500,000-byte payload and verifies the
returned character count and byte digest. Additional cases cover Unicode,
literal key names, CR/LF, tabs, ignored controls, cursor movement, clearing,
and deletion. Reverse-search paste behavior is checked separately.

Printable pasted characters bypass shortcut and completion dispatch after
search/menu handling. Controls retain the existing path, rendering remains
deferred until paste end, and input reads and cancellation checks are unchanged.

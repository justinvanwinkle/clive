# Shell Interface

Status: IMPLEMENTED

## Purpose

Clive presents interaction with large language models as a terminal session. It
uses shell conventions rather than a dashboard, webpage, or collection of framed
panels.

## Supported Environment

- Clive uses ordinary terminal input and output for its base interface.
- Clive delegates line editing, command history, scrolling, selection, wrapping,
  and resizing to the terminal and Python's standard-library `readline` support.
- `curses` may be used for a specific enhancement, but it does not own or redraw
  the session.
- Clive supports Linux, macOS, and Windows Subsystem for Linux.
- Native Windows is not supported.
- Clive does not use Python async functionality. Future concurrent I/O will use
  threads and thread-safe queues.

## Session Behavior

- Running `clive` starts a line-oriented read-evaluate-print loop in the current
  terminal.
- Clive prints output to the terminal and never redraws previous output.
- The prompt is `> `. Standard terminal line editing applies at that prompt.
- Enter submits a non-empty line. Until model integration is specified, ordinary
  input produces `No model is configured.`
- `help` displays the available commands.
- `clear` clears the transcript.
- `login` authenticates a Codex subscription.
- `logout` removes stored Codex credentials.
- `status` reports whether Codex credentials are stored.
- `exit` exits Clive.
- Ctrl-C cancels the current input without exiting and prints `^C`.
- Ctrl-D exits when the terminal reports end-of-file.

# Shell Interface

Status: IMPLEMENTED

## Purpose

Clive presents interaction with large language models as a terminal session. It
uses shell conventions rather than a dashboard, webpage, or collection of framed
panels.

## Supported Environment

- Clive uses Python's standard-library `curses` module.
- Clive supports Linux, macOS, and Windows Subsystem for Linux.
- Native Windows is not supported.
- Clive does not use Python async functionality. Future concurrent I/O will use
  threads and thread-safe queues.

## Session Behavior

- Running `clive` opens a full-terminal session with an append-only transcript and
  one prompt on the bottom line.
- Clive displays no persistent header, sidebar, border, panel, or status bar.
- Printable input appears at the prompt. Backspace removes the last character.
- Enter submits a non-empty line. Until model integration is specified, ordinary
  input produces `No model is configured.`
- `help` displays the available commands.
- `clear` clears the transcript.
- `exit` exits Clive.
- Ctrl-C cancels the current input without exiting and records `^C`.
- Ctrl-D exits only when the current input is empty.
- Page Up and Page Down move through transcript history.
- Terminal resize events redraw the session at the new dimensions.

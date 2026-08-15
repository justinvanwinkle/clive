# Mode Servers

Status: IMPLEMENTED

## Purpose

Clive delegates file-specific behavior to mode MCP servers. The model uses one
file-tool interface and does not select or communicate with modes directly.

## Identification

- `FileIdentifier` identifies a file type without knowing which mode servers
  are available.
- Known filename extensions take precedence over shebangs.
- Files without a known extension may be identified from Python and JavaScript
  shebangs.
- An unknown UTF-8 file is text, and an unknown file containing binary data is
  binary.
- A missing file is text so a plain-text mode can create it.

## Mode Contract

- A mode server has a stable name and declares the file types it understands.
- A mode server accepts MCP-shaped JSON messages and returns a JSON response for
  requests or no response for notifications.
- Built-in and future external mode servers implement the same contract.

## Selection

- A configured mode is selected when it is registered and declares support for
  the identified file type.
- Invalid configured selections fail instead of silently choosing another mode.
- Without configuration, the supporting mode with the lexically smallest name
  is selected. Registration order does not affect the result.
- If no registered mode supports the file type, Clive uses the configured
  fallback mode.
- Duplicate mode names are rejected.

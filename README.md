# Clive

Clive is a shell-like terminal interface for interacting with large language
models. It targets Linux, macOS, and Windows Subsystem for Linux. Native Windows
is not supported.

## Specification Contract

The `spec/` directory and the implementation must always describe the same
functionality:

- Every implemented behavior must have a specification that describes it.
- Every behavior in a specification must be implemented unless it is explicitly
  marked `PLANNED`.
- A functionality change must update its specification and implementation in the
  same change.

This one-to-one relationship is mandatory. Neither unspecified functionality nor
unimplemented, unmarked specifications may be merged.

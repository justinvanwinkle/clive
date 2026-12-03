# Interactive completion snapshots

The session owns completion discovery; the terminal editor matches local data.
See [Shell Interface](shell-interface.md) for matching and editing behavior.

- The editor reads immutable candidates from the session's workers.
  Typing, moving the cursor, and redrawing never enumerate files or contact a
  provider. A changed snapshot can refresh an open editor without a keystroke.
- Model suggestions use the selected provider's catalog and the same
  suppression as the CLI listing. Effort suggestions use the selected model's
  supported levels. The session publishes each model selection; changes clear
  the old effort list immediately, and an earlier lookup cannot publish into
  the new selection. Each source starts discovery when its argument is first
  completed, so opening a session does not fetch unused metadata. A successful
  catalog is reused for selections within the same client. A failed lookup is
  retried by the worker after `[completion].metadata_retry_seconds`, rather
  than becoming a successful empty catalog or blocking the prompt. Unsupported
  effort controls are not an error and produce no suggestions.
- The interactive session explicitly starts and stops file discovery
  and model metadata workers under its shutdown owner. File discovery publishes
  one bounded snapshot for the session's project root. Stopping a worker
  prevents publication of late results; in-flight I/O uses its existing
  provider or Git deadline and shutdown waits only for the configured bound.
- When the input span is unchanged, a refresh preserves the selected candidate
  if it is still present. If it disappeared, Return resumes its ordinary role
  instead of accepting another candidate at the old position.

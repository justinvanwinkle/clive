# System Prompt

Status: IMPLEMENTED

- Clive's provider-independent system prompt lives in
  `clive/system_prompt.md`.
- The top-level `system_prompt_file` configuration key selects the prompt file.
- The default prompt path is relative to the packaged `clive` module. A path in
  a user configuration is relative to that configuration file unless it is
  absolute or begins with `~/`.
- Clive loads the prompt once with the rest of configuration and passes its text
  separately to the selected provider.
- Every model request sends the loaded text as its system instruction.

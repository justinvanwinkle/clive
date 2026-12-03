# Language-server working directories

`WorkspaceModes` owns independent language-mode instances for each resolved
working directory and its filesystem identity. The application supplies its
configured mode factory. The registry constructs a workspace once under its
lock and closes every created mode when the application releases the registry.
Closing prevents new workspace creation. Language-server processes remain lazy.
If a directory is removed and recreated at the same path, the next call uses a
new mode owner rather than a server attached to the old directory. The registry
retains the old owner until shutdown so that calls already using it are not
interrupted.

Every language tool accepts `cwd`. A relative override resolves against its
configured root when called directly. The agent dispatch boundary normally
supplies its already resolved absolute working directory. Relative document
paths resolve against that same directory. The selected workspace owns the
language-server process directory, initialize `rootUri`, and workspace folders.
Selecting a file in another directory does not reuse a server initialized for
the original workspace.

Tool definitions retain their configured capability catalog. Calls select the
matching server and file-type records from the requested workspace. Native LSP
parameters do not contain Clive's `cwd` metadata. Results report the captured
`cwd` outside native LSP data. Resolve, hierarchy, and token-delta calls must
reuse that source directory because opaque state belongs to its server process.
Saved edit proposals retain their absolute document paths, so application
targets the captured documents instead of resolving them again against a later
agent directory.
Intent-based renames pass their captured working directory to the edit applier.
Post-edit diagnostics therefore use the same workspace as symbol resolution
and rename generation, even when another workspace contains an identical path.

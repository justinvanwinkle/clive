# Repository Launcher

Status: IMPLEMENTED

`install.sh` creates `~/.local/bin/clive` as an absolute symlink to the
repository's executable `start.sh`. Repeating installation leaves that link
unchanged. An existing file or symlink to another target causes an error and
is not replaced. The script reports when `~/.local/bin` is absent from `PATH`.

`start.sh` resolves its own location through the symlink and uses the
repository's `pyproject.toml` to read the minimum required uv version. It
first uses a compatible `uv` on `PATH`, then a compatible private copy under
`~/.local/share/clive/bin`. If neither qualifies, it downloads the official
installer over HTTPS with a bounded `curl` request and installs uv in that
private directory without modifying `PATH`. It never upgrades an existing
package-manager copy. A failed download or incompatible installed version
stops before launching Clive.

The launcher executes `uv run --project REPOSITORY clive` with every supplied
argument. The caller's working directory stays unchanged, so project-local
configuration resolves where Clive was invoked. uv owns dependency and Python
selection. `.python-version` pins `3.15t`, so uv selects a free-threaded
CPython 3.15 build for the host platform without requiring a specific patch
release. The console entry point rejects interpreters with the GIL enabled.

import base64
import json
import os
import platform
import shutil
import tarfile
import tempfile
from pathlib import Path
from types import MappingProxyType

from clive.modes.lsp import LspError
from clive.modes.managed import architecture
from clive.modes.managed import download_verified
from clive.modes.managed import ManagedToolEnvironment
from clive.modes.managed import platform_directory
from clive.modes.managed import remaining_seconds
from clive.tools.process import run_process
from clive.tools.tool import displayed_command
from clive.tools.tool import resolve_cwd

_ASSETS = MappingProxyType({
    ("15.2.0", "darwin", "aarch64"): (
        "ripgrep-15.2.0-aarch64-apple-darwin.tar.gz",
        "3750b2e93f37e0c692657da574d7019a101c0084da05a790c83fd335bad973e4",
    ),
    ("15.2.0", "darwin", "x64"): (
        "ripgrep-15.2.0-x86_64-apple-darwin.tar.gz",
        "af7825fcc69a2afc7a7aea55fc9af90e26421d8f20fe59df32e233c0b8a231c1",
    ),
    ("15.2.0", "linux", "aarch64"): (
        "ripgrep-15.2.0-aarch64-unknown-linux-musl.tar.gz",
        "800b1e7206afe799dfb5a6901f23147cfaabe0e52210538100f61e86e1740915",
    ),
    ("15.2.0", "linux", "x64"): (
        "ripgrep-15.2.0-x86_64-unknown-linux-musl.tar.gz",
        "33e15bcf1624b25cdd2a55813a47a2f95dbe126268203e76aa6a585d1e7b149c",
    ),
})


class RipgrepError(RuntimeError):
    pass


class RipgrepEnvironment(ManagedToolEnvironment):
    def __init__(
        self, cache_root, version, *, install_timeout_seconds, lock_poll_seconds
    ):
        self._version = version
        environment = platform_directory(
            cache_root, "ripgrep", f"ripgrep-{version}"
        )
        super().__init__(
            environment / "rg",
            "ripgrep",
            install_timeout_seconds,
            lock_poll_seconds,
        )

    def _install(self, deadline):
        print("Installing managed ripgrep...", flush=True)
        asset, digest = _asset(self._version)
        url = (
            "https://github.com/BurntSushi/ripgrep/releases/download/"
            f"{self._version}/{asset}"
        )
        _install(
            url,
            digest,
            self._executable,
            remaining_seconds(deadline, "ripgrep"),
        )
        print("Managed ripgrep installed.", flush=True)


def _ripgrep_text(value):
    if "text" in value:
        return value["text"]
    return base64.b64decode(value["bytes"]).decode("utf-8", errors="replace")


def _encoded_bytes(value):
    return {"bytes": value["bytes"]} if "bytes" in value else {}


class FileSelection:
    @classmethod
    def from_dict(cls, fields):
        for field in ("include", "exclude"):
            values = fields.get(field, [])
            if not isinstance(values, list) or not all(
                isinstance(value, str) and value for value in values
            ):
                message = f"{field} must be an array of non-empty strings"
                raise ValueError(message)
        for field in ("hidden", "ignored", "follow"):
            if field in fields and not isinstance(fields[field], bool):
                message = f"{field} must be a boolean"
                raise ValueError(message)
        for field, minimum, bound in (
            ("max_file_size", 0, "nonnegative"),
            ("max_results", 1, "positive"),
        ):
            value = fields.get(field, minimum)
            if type(value) is not int or value < minimum:
                message = f"{field} must be a {bound} integer"
                raise ValueError(message)
        return cls(
            hidden=fields.get("hidden", False),
            ignored=fields.get("ignored", False),
            follow=fields.get("follow", False),
            include=fields.get("include", ()),
            exclude=fields.get("exclude", ()),
            max_file_size=fields.get("max_file_size"),
            max_results=fields.get("max_results"),
        )

    def __init__(
        self,
        *,
        hidden=False,
        ignored=False,
        follow=False,
        include=(),
        exclude=(),
        max_file_size=None,
        max_results=None,
    ):
        self.hidden = hidden
        self.ignored = ignored
        self.follow = follow
        self.include = tuple(include)
        self.exclude = tuple(exclude)
        self.max_file_size = max_file_size
        self.max_results = max_results


class RipgrepExecutor:
    def __init__(self, root, command, *, timeout_seconds, max_output_bytes):
        self._root = root
        self._command = command
        self._timeout_seconds = timeout_seconds
        self._max_output_bytes = max_output_bytes

    def glob(self, pattern, cancel, *, cwd=None, selection=None):
        selection = FileSelection() if selection is None else selection
        root = resolve_cwd(self._root, cwd)
        command = [*self._base_command(selection), "--files", "--null"]
        if pattern is not None:
            command.extend(("--glob", pattern))
        command.append(".")
        # A glob that matches no file is an empty result, not a failure:
        # ripgrep reports "nothing matched" as exit status 1.
        result = self._run(command, cancel, root=root)
        if result["status"] not in {"ok", "failed"}:
            return result
        paths = sorted(
            value.removeprefix("./")
            for value in result.pop("stdout").decode().split("\0")
            if value
        )
        maximum = selection.max_results
        result["truncated"] = maximum is not None and len(paths) > maximum
        if maximum is not None:
            paths = paths[:maximum]
        result["paths"] = paths
        return result

    def search(
        self,
        pattern,
        cancel,
        *,
        cwd=None,
        selection=None,
        paths=(),
        fixed_strings=False,
    ):
        selection = FileSelection() if selection is None else selection
        root = resolve_cwd(self._root, cwd)
        command = [
            *self._base_command(selection),
            "--json",
            "--line-number",
            "--column",
            "--color",
            "never",
        ]
        if fixed_strings:
            command.append("--fixed-strings")
        command.extend(("--", pattern))
        command.extend(paths or (".",))
        result = self._run(command, cancel, root=root)
        if result["status"] not in {"ok", "failed"}:
            return result
        matches = []
        maximum = selection.max_results
        for line in result.pop("stdout").splitlines():
            event = json.loads(line)
            if event.get("type") != "match":
                continue
            data = event["data"]
            path = _ripgrep_text(data["path"]).removeprefix("./")
            text = _ripgrep_text(data["lines"]).rstrip("\r\n")
            submatches = [
                {
                    "start": item["start"],
                    "end": item["end"],
                    "text": _ripgrep_text(item["match"]),
                    **_encoded_bytes(item["match"]),
                }
                for item in data["submatches"]
            ]
            matches.append({
                "path": path,
                "line": data["line_number"],
                "column": submatches[0]["start"] + 1,
                "text": text,
                **_encoded_bytes(data["lines"]),
                "submatches": submatches,
            })
        result["truncated"] = maximum is not None and len(matches) > maximum
        if maximum is not None:
            matches = matches[:maximum]
        result["matches"] = matches
        return result

    def _base_command(self, selection):
        try:
            command = [*self._command()]
        except (RipgrepError, LspError, OSError) as error:
            raise RipgrepError(str(error)) from error
        if selection.hidden:
            command.append("--hidden")
        if selection.ignored:
            command.append("--no-ignore")
        if selection.follow:
            command.append("--follow")
        if selection.max_file_size is not None:
            command.extend(("--max-filesize", str(selection.max_file_size)))
        for pattern in selection.include:
            command.extend(("--glob", pattern))
        for pattern in selection.exclude:
            command.extend(("--glob", f"!{pattern}"))
        return command

    def _run(self, command, cancel, *, root):
        try:
            result = self._run_process(command, cancel, root)
        except (OSError, RipgrepError) as error:
            result = {"status": "error", "reason": str(error)}
        # The tool arguments say what was asked for; only the command
        # says what ran, which is what a failure has to be read against.
        return {
            "command": displayed_command(command),
            "cwd": str(root),
            **result,
        }

    def _run_process(self, command, cancel, root):
        with (
            tempfile.TemporaryFile() as stdout,
            tempfile.TemporaryFile() as stderr,
        ):
            outcome = run_process(
                command,
                root,
                stdout,
                stderr,
                timeout_seconds=self._timeout_seconds,
                cancel=cancel,
            )
            stdout.seek(0, os.SEEK_END)
            output_bytes = stdout.tell()
            stdout.seek(0)
            output = stdout.read(self._max_output_bytes + 1)
            stderr.seek(0)
            error = stderr.read(self._max_output_bytes).decode(
                "utf-8", errors="replace"
            )
        if outcome.timed_out:
            return {"status": "timeout", "reason": "ripgrep timed out"}
        if cancel.is_cancelled:
            return {"status": "interrupted"}
        if output_bytes > self._max_output_bytes:
            return {
                "status": "error",
                "reason": (
                    f"ripgrep output exceeded {self._max_output_bytes} bytes"
                ),
            }
        success = outcome.exit_code in (0, 1)
        if not success:
            # Exit 2 can accompany valid stdout, such as matches found before
            # an unreadable file. Status must not discard those useful results.
            return {
                "status": "failed",
                "exit_code": outcome.exit_code,
                "stderr": error,
                "stdout": output,
            }
        # No exit status beside "ok": a no-match run exits 1, and the
        # empty result already reports that without contradicting it.
        return {"status": "ok", "stdout": output}


def _asset(version):
    system = platform.system().lower() or "unknown"
    machine_architecture = architecture(platform.machine()) or "unknown"
    asset = _ASSETS.get((version, system, machine_architecture))
    if asset is None:
        message = (
            f"ripgrep {version} is unsupported on "
            f"{system}/{machine_architecture}"
        )
        raise RipgrepError(message)
    return asset


def _install(url, digest, target, timeout):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        archive_path = Path(directory) / "ripgrep.tar.gz"
        installed = Path(directory) / "rg"
        download_verified(url, digest, archive_path, timeout, "ripgrep")
        with tarfile.open(archive_path, "r:gz") as archive:
            members = []
            for member in archive.getmembers():
                if member.isfile() and Path(member.name).name == "rg":
                    members.append(member)
            if len(members) != 1:
                message = "ripgrep archive does not contain one rg"
                raise RipgrepError(message)
            source = archive.extractfile(members[0])
            if source is None:
                message = "ripgrep archive executable is unreadable"
                raise RipgrepError(message)
            with source, installed.open("wb") as output:
                shutil.copyfileobj(source, output)
        installed.chmod(0o755)
        os.replace(installed, target)

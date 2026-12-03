import json
import logging
import re
import threading
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

from clive.constants import COMMAND_OUTPUT_ALIASES_FILENAME
from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import FS_RESULT_PRODUCER
from clive.constants import FS_SUCCESS_STATUSES
from clive.constants import JSON_QUERY_TOOL_NAME
from clive.constants import OUTPUT_KIND_UNKNOWN
from clive.constants import PREFIX_LOG_FILENAME
from clive.constants import READ_COMMAND_OUTPUT_TOOL_NAME
from clive.constants import RIPGREP_TOOL_NAME
from clive.constants import RUN_EXPECT_REQUIRED_MESSAGE
from clive.constants import RUN_TIMEOUT_OVERRIDE_MAX_SECONDS
from clive.constants import SEVERITY_NAMES
from clive.constants import TOOL_PREVIEW_LINE_CHARS
from clive.constants import TOOL_PREVIEW_LINES
from clive.editing.patch import PatchError
from clive.editing.undo import UndoManager
from clive.editing.undo import UndoUnavailable
from clive.mode_router import ModeError
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import read_output_metadata
from clive.read_context import ReadContext
from clive.tool_expectation import expectation_schema
from clive.tool_expectation import run_expectation_schema
from clive.tools.arguments import ToolInputError
from clive.tools.catalog import ToolCatalog
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.lsp_rename import create_lsp_rename_tools
from clive.tools.result import ToolResult
from clive.tools.ripgrep import FileSelection
from clive.tools.ripgrep import RipgrepExecutor
from clive.tools.shell import ShellExecutor
from clive.tools.tool import AICallableTool
from clive.tools.tool import contains_encoded_payload
from clive.tools.tool import Invocation
from clive.tools.tool import invocation_resources
from clive.tools.tool import output_artifact_result
from clive.tools.tool import output_file_references
from clive.tools.tool import path_instruction_directories
from clive.tools.tool import resolve_cwd
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import shell_join
from clive.tools.tool import ToolDefinition
from clive.tools.tool import ToolOperation

log = logging.getLogger(__name__)

_EXPECT_NOTE = (
    "\nEvery call requires an expect object with one or more resource "
    "expectations."
)
_FS_DESCRIPTION = (
    """The read operation is file-only; directories are rejected.
Use glob to list directory contents without reading them.
Batched file operations must be sent in order. Give every op a short key that
is unique across the whole session. Keys from earlier fs calls stay reserved;
undo refers to them. Operations execute sequentially.
These are the only operations. There is no parallel operation.
- read accepts one file path or a file glob. Optional start_line and end_line
  select an inclusive range. Use head or tail to select the first or last N
  lines per file without a prior line count. Counts must be positive integers.
  Choose head, tail, or a range, not a combination. line_numbers labels lines
  with their original positions. Routine read bodies stay off-screen;
  terminal summaries identify the files and selected ranges.
  Exact full-file rereads return unchanged or a unified diff only while their
  baseline remains in retained history; otherwise they return full content.
- glob lists matching paths without reading their contents.
- patch applies V4A Update/Add/Delete File sections using context and @@
  anchors, never line numbers.
- apply_lsp_edit applies a saved LSP proposal_id through the patch/undo path;
  stale files are rejected before writing. Do not translate LSP ranges yourself.
- undo reverts the patch op named by of.
- diagnostics returns fresh language-server diagnostics.
Examples:
- Exact read: {"ops":[{"key":"read-config","op":"read",
  "path":"clive/default.toml"}]}
- Directory listing: {"ops":[{"key":"list-spec","op":"glob",
  "pattern":"spec/**/*"}]}
- Numbered glob range: {"ops":[{"key":"read-tests","op":"read",
  "path":"tests/**/*.py","start_line":10,"end_line":30,
  "line_numbers":true}]}
- Head: {"ops":[{"key":"file-start","op":"read","path":"README.md",
  "head":20}]}
- Tail: {"ops":[{"key":"log-end","op":"read","path":"app.log",
  "tail":40,"line_numbers":true}]}
- Patch: {"ops":[{"key":"edit","op":"patch","document":
  "*** Begin Patch\\n*** Add File: a.txt\\n+new\\n*** End Patch"}]}
- Undo: {"ops":[{"key":"undo-edit","op":"undo","of":"edit"}]}
- Apply LSP edit: {"ops":[{"key":"apply-rename","op":"apply_lsp_edit",
  "proposal_id":"ID_FROM_LSP_RESULT"}]}
- Diagnostics: {"ops":[{"key":"check","op":"diagnostics",
  "path":"clive/app.py"}]}"""
    + _EXPECT_NOTE
)

_FS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "unique short op identifier",
                    },
                    "op": {
                        "type": "string",
                        "enum": [
                            "read",
                            "patch",
                            "apply_lsp_edit",
                            "undo",
                            "diagnostics",
                            "glob",
                        ],
                    },
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                    "head": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Select the first N lines of each file.",
                    },
                    "tail": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Select the last N lines of each file.",
                    },
                    "line_numbers": {"type": "boolean"},
                    "document": {"type": "string"},
                    "proposal_id": {"type": "string", "minLength": 1},
                    "of": {"type": "string"},
                    "pattern": {"type": "string"},
                    "hidden": {"type": "boolean"},
                    "ignored": {"type": "boolean"},
                    "follow": {"type": "boolean"},
                    "include": {"type": "array", "items": {"type": "string"}},
                    "exclude": {"type": "array", "items": {"type": "string"}},
                    "max_results": {"type": "integer", "minimum": 1},
                },
                "required": ["key", "op"],
            },
        },
        "expect": expectation_schema(),
    },
    "required": ["ops", "expect"],
}

_RUN_DESCRIPTION = """Run a non-interactive command directly in the workspace.
Pass a non-empty string argument list. Use zsh -c only for shell syntax.
Standard output and error are merged; long output is visibly truncated.
Every result reports elapsed_ms wall time. Do not wrap a command with time or
/usr/bin/time solely to measure its duration.
Every call must set expected_bytes and expected_time. They are failure limits,
not estimates. Set each to the point where a human would stop and revise the
command because its output volume or runtime indicates something is wrong.
Optional timeout_seconds overrides the configured command timeout, up to 1200
seconds. Use longer timeouts only for a clear need, such as waiting for CI.
The expect.expected_time deadline still applies independently.
Examples: direct command {"command":["python","-m","pytest","-q"]}; shell
syntax {"command":["zsh","-c","printf '%s\\n' *.py"]}."""

_RUN_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
        },
        "cwd": {"type": "string", "minLength": 1},
        "timeout_seconds": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": RUN_TIMEOUT_OVERRIDE_MAX_SECONDS,
            "description": (
                "Per-call command timeout in seconds. Omit to use the "
                "configured default (120 seconds)."
            ),
        },
        "expect": run_expectation_schema(),
    },
    "required": ["command", "expect"],
}

_READ_COMMAND_OUTPUT_DESCRIPTION = (
    "Read the complete output artifact for the most recent run invocation "
    "with the given alias. The alias is the run call's key. Reusing an alias "
    "replaces its target as soon as the newer invocation starts, regardless "
    "of whether that invocation succeeds, fails, times out, or is interrupted. "
    "Example: alias='test-suite'." + _EXPECT_NOTE
)

_READ_COMMAND_OUTPUT_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "alias": {"type": "string", "minLength": 1},
        "expect": expectation_schema(),
    },
    "required": ["alias", "expect"],
    "additionalProperties": False,
}

_JSON_QUERY_DESCRIPTION = (
    """Query or transform a JSON or JSONL file with an
arbitrary jq-compatible jaq filter. Relative paths resolve from the workspace.
Pipes, selectors, maps, filters, grouping, sorting, and reductions are
supported. Output is compact newline-delimited JSON. Examples:
{"filter":".users[] | .name","path":"users.json"};
{"filter":"select(.status == \\"failed\\")","path":"events.jsonl"}.
"""
    + _EXPECT_NOTE
)
_JSON_QUERY_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "filter": {"type": "string", "minLength": 1},
        "path": {"type": "string", "minLength": 1},
        "expect": expectation_schema(),
    },
    "required": ["filter", "path", "expect"],
    "additionalProperties": False,
}

_RIPGREP_DESCRIPTION = (
    "Search workspace files with managed ripgrep. Returns normalized path, "
    "line, column, text, and submatch ranges. Honors ignore files by default. "
    "Example: pattern='class .*Error', paths=['clive']." + _EXPECT_NOTE
)
_RIPGREP_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "minLength": 1},
        "paths": {"type": "array", "items": {"type": "string"}},
        "fixed_strings": {"type": "boolean"},
        "hidden": {"type": "boolean"},
        "ignored": {"type": "boolean"},
        "follow": {"type": "boolean"},
        "include": {"type": "array", "items": {"type": "string"}},
        "exclude": {"type": "array", "items": {"type": "string"}},
        "max_file_size": {"type": "integer", "minimum": 0},
        "max_results": {"type": "integer", "minimum": 1},
        "expect": expectation_schema(),
    },
    "required": ["pattern", "expect"],
    "additionalProperties": False,
}

_READ_SCREEN_DESCRIPTION = """Read text and styling from the visible terminal.
With no bounds, returns all cells. Bounded coordinates start at the bottom-left;
x increases right and y increases up. Returned lines run top to bottom. Styled
runs include exact text, colors, and attributes. Examples: whole screen with
{}; a 40-by-10 region with {"x":5,"y":3,"width":40,"height":10}."""
_READ_SCREEN_DESCRIPTION += _EXPECT_NOTE

_READ_SCREEN_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "x": {
            "type": "integer",
            "minimum": 0,
            "description": "column of the lower-left cell; increases right",
        },
        "y": {
            "type": "integer",
            "minimum": 0,
            "description": "row of the lower-left cell; increases upward",
        },
        "width": {
            "type": "integer",
            "minimum": 1,
            "description": "number of terminal columns to capture",
        },
        "height": {
            "type": "integer",
            "minimum": 1,
            "description": "number of terminal rows to capture",
        },
        "expect": expectation_schema(),
    },
    "required": ["expect"],
    "additionalProperties": False,
}

_TTY_INFO_DESCRIPTION = """Report TTY devices, dimensions, encoding, process
groups, environment, termios settings, and capture scope. Example: call with
{} when diagnosing dimensions, input mode, or capture availability."""
_TTY_INFO_DESCRIPTION += _EXPECT_NOTE

_TTY_INFO_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"expect": expectation_schema()},
    "required": ["expect"],
    "additionalProperties": False,
}


class CommandOutputRegistry:
    def __init__(self, session_directory):
        self._session_directory = Path(session_directory).resolve()
        self._index_path = (
            self._session_directory / COMMAND_OUTPUT_ALIASES_FILENAME
        )
        self._lock = threading.Lock()
        self._aliases = self._load()

    def record(self, alias, output_path):
        if not isinstance(alias, str) or not alias:
            return True
        output_path = Path(output_path).resolve()
        directory = self._session_directory / COMMAND_OUTPUT_DIRECTORY
        if output_path.parent != directory:
            return False
        with self._lock:
            self._aliases[alias] = output_path.name
            try:
                self._persist()
            except OSError as error:
                log.warning("could not save command output aliases: %s", error)
        return True

    def find(self, alias):
        with self._lock:
            filename = self._aliases.get(alias)
        if filename is None:
            return None
        directory = self._session_directory / COMMAND_OUTPUT_DIRECTORY
        path = directory / filename
        if path.is_symlink() or path.resolve().parent != directory:
            message = "command output alias does not point to its original file"
            raise ValueError(message)
        return path

    def _load(self):
        try:
            value = json.loads(self._index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            log.warning("could not load command output aliases: %s", error)
            return {}
        if not isinstance(value, dict):
            log.warning("command output aliases are not an object")
            return {}
        aliases = {}
        for alias, filename in value.items():
            if not isinstance(alias, str) or not isinstance(filename, str):
                continue
            path = Path(filename)
            if path.name == filename:
                aliases[alias] = filename
        return aliases

    def _persist(self):
        self._session_directory.mkdir(parents=True, exist_ok=True)
        temporary = self._index_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self._aliases, sort_keys=True), encoding="utf-8"
        )
        temporary.replace(self._index_path)


class RunTool(AICallableTool):
    expectation_error = RUN_EXPECT_REQUIRED_MESSAGE
    terminal_output = True

    def from_dict(self, fields, inputs):
        command = self._command(fields)
        if not command:
            reason = "shell needs a non-empty string argument list"
            raise ToolInputError(
                ToolResult.from_details(
                    {
                        "key": "run",
                        "status": "error",
                        "elapsed_ms": 0,
                        "reason": reason,
                    },
                    failed=True,
                )
            )
        timeout_seconds = fields.get("timeout_seconds")
        if "timeout_seconds" in fields and (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not 0 < timeout_seconds <= RUN_TIMEOUT_OVERRIDE_MAX_SECONDS
        ):
            message = (
                "timeout_seconds must be a number greater than 0 and at most "
                f"{RUN_TIMEOUT_OVERRIDE_MAX_SECONDS}"
            )
            raise ValueError(message)
        return RunTool(
            self._shell,
            self._outputs,
            command=command,
            cwd=inputs.cwd,
            key=inputs.key,
            timeout=timeout_seconds,
        )

    def execute(self, cancel, output_path=None):
        if output_path is None:
            output_path = self._shell.reserve_output()
        if self._outputs is not None and not self._outputs.record(
            self._key, output_path
        ):
            return ToolResult.error(
                "command output path is outside the session"
            )
        result = self._shell.execute(
            "run",
            list(self._argv),
            cancel,
            cwd=self._cwd,
            output_path=output_path,
            timeout_seconds=self._timeout,
        )
        return output_artifact_result(_status_result(result), native=True)

    def __init__(
        self,
        shell,
        outputs=None,
        *,
        command=(),
        cwd=None,
        key=None,
        timeout=None,
    ):
        super().__init__(
            "run",
            _RUN_DESCRIPTION,
            _RUN_INPUT_SCHEMA,
            supports_ansi_stripping=True,
        )
        self._shell = shell
        self._outputs = outputs
        self._argv = command
        self._cwd = cwd
        self._key = key
        self._timeout = timeout

    def invocations(self, arguments):
        command = self._command(arguments)
        domain = tuple(
            (field, arguments[field])
            for field in ("cwd", "timeout_seconds")
            if field in arguments
        )
        return (
            Invocation(
                arguments.get("key", self.name),
                command if command is not None else (self.name,),
                domain,
                invocation_resources(arguments),
                arguments.get("background") is True,
            ),
        )

    def background_command(self):
        return shell_join(self._argv)

    def _command(self, arguments):
        command = arguments.get("command")
        if isinstance(command, list) and all(
            isinstance(part, str) for part in command
        ):
            return tuple(command)
        return None


class ReadCommandOutputTool(AICallableTool):
    def __init__(self, outputs, *, alias=None):
        super().__init__(
            READ_COMMAND_OUTPUT_TOOL_NAME,
            _READ_COMMAND_OUTPUT_DESCRIPTION,
            _READ_COMMAND_OUTPUT_INPUT_SCHEMA,
            supports_ansi_stripping=True,
        )
        self._outputs = outputs
        self._alias = alias

    def from_dict(self, fields, inputs):
        alias = fields.get("alias")
        if not isinstance(alias, str) or not alias:
            msg = "arguments.alias must be a string"
            raise ValueError(msg)
        return ReadCommandOutputTool(self._outputs, alias=alias)

    def execute(self, cancel, output_path=None):
        alias = self._alias
        try:
            output_path = self._outputs.find(alias)
        except (OSError, ValueError) as error:
            return _error_result(str(error))
        if output_path is None:
            return _error_result(f"unknown command alias {alias!r}")
        if not output_path.is_file():
            return _error_result(
                f"command output unavailable for alias {alias!r}"
            )
        metadata = read_output_metadata(output_path)
        result = {"status": "ok", "output_path": str(output_path), **metadata}
        if metadata["output_kind"] != "terminal":
            result["output_display"] = "reference"
            result["bytes"] = output_path.stat().st_size
        return output_artifact_result(
            ToolResult.from_details(result), native=True
        )


class JsonQueryTool(AICallableTool):
    result_filter_allowed = False

    def __init__(self, executor, *, query=None, path=None, cwd=None):
        super().__init__(
            JSON_QUERY_TOOL_NAME,
            _JSON_QUERY_DESCRIPTION,
            _JSON_QUERY_INPUT_SCHEMA,
        )
        self._executor = executor
        self._filter = query
        self._path = path
        self._cwd = cwd

    def instruction_directories(self):
        return path_instruction_directories(self._cwd, self._path)

    def from_dict(self, fields, inputs):
        query, path = fields.get("filter"), fields.get("path")
        for name, value in (("filter", query), ("path", path)):
            if not isinstance(value, str) or not value:
                msg = f"arguments.{name} must be a string"
                raise ValueError(msg)
        return JsonQueryTool(
            self._executor, query=query, path=path, cwd=inputs.cwd
        )

    def present_compact(self, arguments, output, *, detail_path=None):
        result = output.details
        if not result or "output_path" not in result:
            return super().present_compact(
                arguments, output, detail_path=detail_path
            )
        references = f"<clive>{output_file_references(result)}</clive>"
        if not output.failed:
            return ResultPresentation("xml", references)
        diagnostic = None
        if (
            self._executor is not None
            and output.artifact_path == result["output_path"]
        ):
            diagnostic = self._executor.diagnostic(result["output_path"])
        exit_code = result.get("exit_code")
        if type(exit_code) is int:
            if diagnostic:
                reason = f"exit code {exit_code}: {diagnostic}"
            else:
                reason = f"exit code {exit_code}"
        elif diagnostic:
            reason = diagnostic
        else:
            reason = safe_display_text(result.get("reason"), "query failed")
        key = safe_display_text(arguments.get("key"), self.name)
        failure = ResultPresentation("error", reason, key).render()
        return ResultPresentation("xml", f"{references}{failure}")

    def execute(self, cancel, output_path=None):
        result = self._executor.execute(
            self._filter, self._path, cancel, cwd=self._cwd
        )
        return output_artifact_result(_status_result(result))


class RipgrepTool(AICallableTool):
    result_filter_allowed = False

    def __init__(
        self,
        executor,
        *,
        pattern=None,
        paths=(),
        fixed_strings=False,
        selection=None,
        cwd=None,
    ):
        super().__init__(
            RIPGREP_TOOL_NAME, _RIPGREP_DESCRIPTION, _RIPGREP_INPUT_SCHEMA
        )
        self._executor = executor
        self._pattern = pattern
        self._paths = paths
        self._fixed_strings = fixed_strings
        self._selection = selection
        self._cwd = cwd

    def invocations(self, arguments):
        invocation = super().invocations(arguments)[0]
        return (
            Invocation(
                invocation.key,
                ("grep",),
                invocation.arguments,
                invocation.resources,
                invocation.background,
            ),
        )

    def instruction_directories(self):
        if not self._paths:
            return ()
        assert self._cwd is not None
        root = Path(self._cwd)
        directories = []
        for value in self._paths:
            if not isinstance(value, str) or not value:
                continue
            path = root / Path(value).expanduser()
            directories.append(path if path.is_dir() else path.parent)
        return tuple(directories)

    def present(self, arguments, output):
        result = output.details
        if result is None:
            return ResultPresentation("text", output.text)
        matches = result.get("matches", ())
        lines = [
            f"{match['path']}:{match['line']}:{match['column']}:"
            f"{match['text'].rstrip()}"
            for match in matches
        ]
        content = ResultPresentation("text", "\n".join(lines))
        if not output.failed:
            return content
        reason = (
            result.get("reason")
            or result.get("stderr")
            or result.get("error")
            or result.get("status", "unknown result")
        )
        if result.get("exit_code") is not None:
            reason = f"exit {result['exit_code']}: {reason}"
        failure = ResultPresentation(
            "error", str(reason).strip(), arguments.get("key", self.name)
        )
        return ResultPresentation(
            "xml", f"{content.render()}{failure.render()}"
        )

    def present_compact(self, arguments, output, *, detail_path=None):
        result = output.details
        if result is None:
            return ResultPresentation(
                "error", "invalid search result", self.name
            )
        if output.failed or not isinstance(result.get("matches"), list):
            return self._present_failure(arguments, result, detail_path)
        pattern = arguments.get("pattern")
        rows = []
        if isinstance(pattern, str):
            scope = ", ".join(
                _context_text(path) for path in arguments.get("paths") or ["."]
            )
            rows.append(f"Searched {_context_text(pattern)} in {scope}")
        count = len(result["matches"])
        label = "match" if count == 1 else "matches"
        suffix = " (truncated)" if result.get("truncated") else ""
        rows.append(f"{count} {label}{suffix}")
        rows = [_clip_context_row(row) for row in rows]
        rows.append(f"Full context: {detail_path or PREFIX_LOG_FILENAME}")
        return ResultPresentation("text", "\n".join(rows))

    def _present_failure(self, arguments, result, detail_path):
        matches = result.get("matches")
        rows = []
        if isinstance(matches, list):
            for match in matches:
                if not isinstance(match, dict):
                    continue
                path = safe_display_text(match.get("path"), "unknown path")
                line = match.get("line")
                column = match.get("column")
                if type(line) is not int or type(column) is not int:
                    continue
                text = safe_display_text(match.get("text"), "match omitted")
                rows.append(_clip_context_row(f"{path}:{line}:{column}:{text}"))
        reason = (
            result.get("reason")
            or result.get("stderr")
            or result.get("error")
            or result.get("status")
        )
        reason = safe_display_text(reason, "search failed")
        if type(result.get("exit_code")) is int:
            reason = f"exit {result['exit_code']}: {reason}"
        reason += f"\nFull context: {detail_path or PREFIX_LOG_FILENAME}"
        key = safe_display_text(arguments.get("key"), self.name)
        content = ResultPresentation("text", "\n".join(rows)).render() or ""
        failure = ResultPresentation("error", reason, key).render()
        return ResultPresentation("xml", f"{content}{failure}")

    def from_dict(self, fields, inputs):
        pattern = fields.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            message = "pattern must be a non-empty string"
            raise ValueError(message)
        paths = fields.get("paths", [])
        if not isinstance(paths, list) or not all(
            isinstance(path, str) and path for path in paths
        ):
            message = "paths must be an array of non-empty strings"
            raise ValueError(message)
        fixed_strings = fields.get("fixed_strings", False)
        if not isinstance(fixed_strings, bool):
            message = "fixed_strings must be a boolean"
            raise ValueError(message)
        return RipgrepTool(
            self._executor,
            pattern=pattern,
            paths=tuple(paths),
            fixed_strings=fixed_strings,
            selection=FileSelection.from_dict(fields),
            cwd=inputs.cwd,
        )

    def execute(self, cancel, output_path=None):
        result = self._executor.search(
            self._pattern,
            cancel,
            cwd=self._cwd,
            selection=self._selection,
            paths=self._paths,
            fixed_strings=self._fixed_strings,
        )
        return _status_result(result)


def _screen_input_error(reason):
    return ToolResult.from_details(
        {"status": "error", "reason": reason}, failed=True
    )


class ReadScreenTool(AICallableTool):
    def __init__(self, terminal_screen, *, region=()):
        super().__init__(
            "read_screen", _READ_SCREEN_DESCRIPTION, _READ_SCREEN_INPUT_SCHEMA
        )
        self._terminal_screen = terminal_screen
        self._region = region

    def from_dict(self, fields, inputs):
        bounds = ("x", "y", "width", "height")
        if fields.keys() - set(bounds):
            raise ToolInputError(
                _screen_input_error("only x, y, width, and height are accepted")
            )
        region = ()
        if fields:
            if fields.keys() != set(bounds):
                raise ToolInputError(
                    _screen_input_error(
                        "a region needs x, y, width, and height"
                    )
                )
            region = tuple(fields[axis] for axis in bounds)
            if any(type(value) is not int for value in region):
                raise ToolInputError(
                    _screen_input_error(
                        "region coordinates and size must be integers"
                    )
                )
        return ReadScreenTool(self._terminal_screen, region=region)

    def execute(self, cancel, output_path=None):
        if self._terminal_screen is None:
            return ToolResult.error("terminal capture is unavailable")
        return _status_result(self._terminal_screen.read_region(*self._region))


class TtyInfoTool(AICallableTool):
    def __init__(self, terminal_screen):
        super().__init__(
            "tty_info", _TTY_INFO_DESCRIPTION, _TTY_INFO_INPUT_SCHEMA
        )
        self._terminal_screen = terminal_screen

    def from_dict(self, fields, inputs):
        if fields:
            msg = "tty_info does not accept operation arguments"
            raise ValueError(msg)
        return TtyInfoTool(self._terminal_screen)

    def execute(self, cancel, output_path=None):
        if self._terminal_screen is None:
            return ToolResult.error("terminal capture is unavailable")
        return ToolResult.from_details(self._terminal_screen.info())


class FileOperation(NamedTuple):
    key: str | None
    action: object
    fields: dict
    selection: FileSelection | None
    error: str | None

    @classmethod
    def from_dict(cls, fields):
        key = fields.get("key")
        action = fields.get("op")
        path = fields.get("path")
        pattern = fields.get("pattern")
        selection = None
        error = None
        if not isinstance(key, str) or not key:
            key = None
            error = "every op needs a string key"
        elif action not in (
            "read",
            "patch",
            "apply_lsp_edit",
            "undo",
            "diagnostics",
            "glob",
        ):
            error = f"unknown op {action!r}"
        elif action == "diagnostics" and (
            not isinstance(path, str) or not path
        ):
            error = "diagnostics needs a path"
        elif action == "glob":
            if not isinstance(pattern, str) or not pattern:
                error = "glob needs a non-empty pattern"
            else:
                try:
                    selection = FileSelection.from_dict(fields)
                except ValueError as failure:
                    error = str(failure)
        return cls(key, action, dict(fields), selection, error)


class FilesystemTool(ToolDefinition):
    def __init__(self, executor):
        super().__init__(
            "fs",
            _FS_DESCRIPTION,
            _FS_INPUT_SCHEMA,
            supports_ansi_stripping=True,
        )
        self._executor = executor

    def from_dict(self, fields, inputs):
        operations = self._parse_operations(fields)
        strip = fields.get("strip_ansi_colors", True)
        if not isinstance(strip, bool):
            message = "strip_ansi_colors must be a boolean"
            raise ValueError(message)
        return FilesystemCall(
            self._executor,
            operations,
            inputs.cwd,
            strip,
            inputs.read_context(),
            inputs.instruction_guard(),
        )

    def _parse_operations(self, fields):
        ops = fields.get("ops")
        if not isinstance(ops, list):
            message = "arguments.ops must be an array"
            raise ValueError(message)
        if not all(isinstance(op, dict) for op in ops):
            message = "every operation must be an object"
            raise ValueError(message)
        return tuple(FileOperation.from_dict(op) for op in ops)

    def invocations(self, arguments):
        operations = arguments.get("ops")
        if not isinstance(operations, list) or not all(
            isinstance(operation, dict) for operation in operations
        ):
            return super().invocations(arguments)
        resources = invocation_resources(arguments)
        background = arguments.get("background") is True
        result = []
        for operation in operations:
            domain_items = []
            for key, value in operation.items():
                if key not in {"key", "op", "document"}:
                    domain_items.append((key, value))
            domain = tuple(domain_items)
            if operation.get("op") == "patch":
                document = operation.get("document")
                paths = re.findall(
                    r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$",
                    document if isinstance(document, str) else "",
                )
                domain = (*domain, ("paths", paths))
            if "cwd" in arguments:
                domain = (*domain, ("cwd", arguments["cwd"]))
            result.append(
                Invocation(
                    operation.get("key", "?"),
                    (operation.get("op", "fs"),),
                    domain,
                    resources,
                    background,
                )
            )
        return tuple(result)

    def present(self, arguments, output):
        if output.details is not None and "fs_display" in output.details:
            fragments = []
            for section in output.details["fs_display"]:
                fragments.append(
                    ResultPresentation(
                        "raw_markdown",
                        section["markdown"],
                        raw_paths=tuple(section["raw_output_paths"]),
                    ).render()
                )
            return ResultPresentation("xml", "".join(fragments))
        return ResultPresentation("markdown", _trim_fs_header(output.text))

    def model_output(self, arguments, output):
        if output.details is not None and "fs_display" in output.details:
            return output.text
        operations = arguments.get("ops", ())
        if not any(
            isinstance(operation, dict) and operation.get("op") == "read"
            for operation in operations
        ):
            return output.text
        return super().model_output(arguments, output)

    def present_compact(self, arguments, output, *, detail_path=None):
        details = output.details
        if details is None:
            key = safe_display_text(arguments.get("key"), self.name)
            reason = safe_display_text(output.text, "invalid filesystem result")
            reason += f"\nFull context: {detail_path or PREFIX_LOG_FILENAME}"
            return ResultPresentation("error", reason, key)
        if "fs_display" not in details:
            error = details.get("error")
            reason = safe_display_text(error, "invalid filesystem result")
            key = safe_display_text(arguments.get("key"), self.name)
            return ResultPresentation("error", reason, key)
        fragments = []
        shown_rows = 0
        omitted_rows = 0
        hidden_context = False
        truncated_context = 0
        for section in details["fs_display"]:
            compact = section.get("compact_markdown")
            if compact is None or section["raw_output_paths"]:
                markdown = section["markdown"]
                if contains_encoded_payload(markdown):
                    markdown = (
                        "Encoded content omitted. "
                        f"Full context: {detail_path or PREFIX_LOG_FILENAME}"
                    )
                fragments.append(
                    ResultPresentation(
                        "raw_markdown",
                        markdown,
                        raw_paths=tuple(section["raw_output_paths"]),
                    ).render()
                )
                continue
            hidden_context = True
            truncated_context += bool(section.get("context_truncated"))
            rows = compact.splitlines()
            remaining = max(0, TOOL_PREVIEW_LINES - shown_rows)
            visible = rows[:remaining]
            omitted_rows += len(rows) - len(visible)
            shown_rows += len(visible)
            if visible:
                fragments.append(
                    ResultPresentation(
                        "text",
                        "\n".join(_clip_context_row(row) for row in visible),
                    ).render()
                )
        if hidden_context:
            rows = []
            if omitted_rows:
                rows.append(f"+{omitted_rows} context rows omitted")
            rows.append(f"Full context: {detail_path or PREFIX_LOG_FILENAME}")
            if truncated_context:
                rows.append(f"{truncated_context} truncated listings")
            fragments.append(
                ResultPresentation("text", "\n".join(rows)).render()
            )
        return ResultPresentation("xml", "\n".join(fragments))


class FilesystemCall(ToolOperation):
    name = "fs"

    def __init__(self, executor, operations, cwd, strip, context, guard):
        self._executor = executor
        self.operations = operations
        self.cwd = cwd
        self.strip = strip
        self.context = ReadContext() if context is None else context
        self.guard = guard

    def instruction_directories(self):
        return self._executor.instruction_directories(self.operations, self.cwd)

    @property
    def read_only_safe(self):
        return all(
            op.action in ("read", "glob", "diagnostics")
            for op in self.operations
        )

    def execute(self, cancel, output_path=None):
        return self._executor.execute(self, cancel)


class FilesystemExecutor:
    def __init__(self, base_text, ripgrep, used_keys, proposals, modes_for):
        self._base_text = base_text
        self._ripgrep = ripgrep
        self._used_keys = used_keys
        self._lsp_proposals = proposals
        self._modes_for = modes_for
        self._lock = threading.Lock()

    def execute(self, call, cancel):
        with self._lock:
            result = self._batch(call, cancel)
        result = result._replace(producer=FS_RESULT_PRODUCER)
        if result.details and "results" in result.details:
            return _format_fs_result(result, call.operations)
        return result

    def instruction_directories(self, operations, cwd):
        # Undo records and proposal state have the same owner as execution.
        if not self._lock.acquire(blocking=False):
            message = "Filesystem is busy; retry after its current batch ends"
            raise RuntimeError(message)
        try:
            base_text = self._base_text.at_directory(cwd)
            return self._instruction_directories(operations, base_text)
        finally:
            self._lock.release()

    def _instruction_directories(self, operations, base_text):
        directories = set()
        for operation in operations:
            try:
                if operation.action == "apply_lsp_edit":
                    edits = self._lsp_proposals.application_records(
                        operation.fields.get("proposal_id")
                    )
                    paths = tuple(edit.path for edit in edits)
                else:
                    paths = base_text.instruction_paths(
                        operation.action,
                        document=operation.fields.get("document"),
                        undo_key=operation.fields.get("of"),
                        path=operation.fields.get("path"),
                    )
            except ValueError, TypeError, PatchError, UndoUnavailable:
                # Execution reports invalid operations individually. A
                # later valid operation still needs its scopes checked.
                continue
            directories.update(path.parent for path in paths)
        return tuple(sorted(directories))

    def _batch(self, call, cancel):
        try:
            base_text = self._base_text.at_directory(
                resolve_cwd(self._base_text.root, call.cwd)
            )
        except ValueError as error:
            return ToolResult.error(str(error))
        changes = []
        results = []
        log.info("fs batch starting operations=%d", len(call.operations))
        for op in call.operations:
            if cancel.is_cancelled:
                break
            if call.guard is not None:
                try:
                    directories = self._instruction_directories([op], base_text)
                    reason = call.guard.check(directories)
                except (OSError, RuntimeError) as error:
                    reason = f"Instruction discovery failed: {error}"
                if reason is not None:
                    results.append({
                        "key": op.key,
                        "status": "instructions_changed",
                        "reason": reason,
                    })
                    break
            results.append(
                self._execute_operation(op, changes, cancel, call, base_text)
            )
        if changes:
            self._add_diagnostics(results, changes, cancel, base_text=base_text)
        for result in results:
            result["cwd"] = str(base_text.root)
        payload = {"execution": "sequential", "results": results}
        updates = call.context.updates
        if updates:
            payload["read_baselines"] = updates
        interrupted = cancel.is_cancelled
        log.info(
            "fs batch completed operations=%d changes=%d cancelled=%s",
            len(results),
            len(changes),
            interrupted,
        )
        return _fs_tool_result(payload, interrupted=interrupted)

    def _execute_operation(self, op, changes, cancel, call, base_text):
        key = op.key
        if key is None:
            return _op_error(None, op.error)
        if key in self._used_keys:
            return _op_error(key, "duplicate key")
        self._used_keys.add(key)
        if op.error is not None:
            return _op_error(key, op.error)
        log.debug("fs operation starting key=%s action=%s", key, op.action)
        try:
            result = self._dispatch(op, changes, cancel, call, base_text)
        except (OSError, TypeError, ValueError, ModeError) as error:
            log.exception(
                "fs operation failed key=%s action=%s", key, op.action
            )
            return _op_error(key, f"{type(error).__name__}: {error}")
        log.debug(
            "fs operation completed key=%s action=%s status=%s",
            key,
            op.action,
            result.get("status"),
        )
        return result

    def _dispatch(self, op, changes, cancel, call, base_text):
        key = op.key
        action = op.action
        fields = op.fields
        if action == "read":
            return base_text.read(
                key,
                fields.get("path"),
                start_line=fields.get("start_line"),
                end_line=fields.get("end_line"),
                head=fields.get("head"),
                tail=fields.get("tail"),
                line_numbers=fields.get("line_numbers", False),
                strip_ansi_colors=call.strip,
                read_context=call.context,
            )
        if action == "patch":
            return base_text.patch(key, fields.get("document"), changes)
        if action == "apply_lsp_edit":
            return self._apply_lsp_edit(
                key,
                fields.get("proposal_id"),
                changes,
                cancel,
                base_text=base_text,
            )
        if action == "undo":
            return base_text.undo(key, fields.get("of"), changes)
        if action == "diagnostics":
            return self._diagnostics(
                key, fields["path"], cancel, base_text=base_text
            )
        assert action == "glob"
        result = self._ripgrep.glob(
            fields["pattern"],
            cancel,
            cwd=str(base_text.root),
            selection=op.selection,
        )
        return {"key": key, **result}

    def _apply_lsp_edit(self, key, proposal_id, changes, cancel, *, base_text):
        if cancel.is_cancelled:
            return _op_error(key, "interrupted")
        result = self._lsp_proposals.apply(proposal_id, key, base_text, changes)
        result["proposal_id"] = proposal_id
        return result

    def has_operation_key(self, key):
        with self._lock:
            return key in self._used_keys

    def apply_lsp_proposal(self, proposal_id, key, cancel, *, cwd=None):
        with self._lock:
            if cancel.is_cancelled:
                return _op_error(key, "interrupted")
            base_text = self._base_text.at_directory(
                resolve_cwd(self._base_text.root, cwd)
            )
            changes = []
            if key in self._used_keys:
                return _op_error(key, "duplicate key")
            self._used_keys.add(key)
            try:
                result = self._apply_lsp_edit(
                    key, proposal_id, changes, cancel, base_text=base_text
                )
            except (OSError, TypeError, ValueError, ModeError) as error:
                return _op_error(key, f"{type(error).__name__}: {error}")
            if changes:
                self._add_diagnostics(
                    [result], changes, cancel, base_text=base_text
                )
            return result

    def _add_diagnostics(self, results, changes, cancel, *, base_text):
        modes = self._modes_for(base_text.root)
        try:
            diagnostics = modes.notify_changes(
                {"changes": changes}, cancel=cancel
            )
        except ModeError as error:
            for result in results:
                if "files" in result:
                    result["diagnostics_error"] = str(error)
            return
        for result in results:
            files = result.get("files", [])
            changed_paths = {
                str(base_text.resolve(file["path"])) for file in files
            }
            relevant = {
                path: items
                for path, items in diagnostics.items()
                if path in changed_paths
            }
            if relevant:
                result["diagnostics"] = relevant

    def _diagnostics(self, key, path_value, cancel, *, base_text):
        path = base_text.resolve(path_value)
        if not path.is_file():
            return {"key": key, "status": "missing", "path": path_value}
        diagnostics = self._modes_for(base_text.root).diagnostics(
            path, cancel=cancel
        )
        if diagnostics is None:
            return {"key": key, "status": "unsupported", "path": path_value}
        return {
            "key": key,
            "status": "ok",
            "path": path_value,
            "diagnostics": diagnostics,
        }


class BuiltinToolServer:
    def __init__(
        self,
        root,
        undo_manager: UndoManager,
        output_directory,
        *,
        shell_timeout_seconds,
        json_query_command,
        json_query_timeout_seconds,
        ripgrep_command,
        ripgrep_timeout_seconds,
        max_ripgrep_output_bytes,
        max_read_bytes,
        max_shell_output_bytes,
        terminal_screen=None,
        ripgrep_executor=None,
        extra_tools=(),
        lsp_proposals,
        lsp_intent_endpoints=(),
        workspace_modes,
    ):
        self.directory = Path(root).absolute()
        root = Path(root)
        session_directory = Path(output_directory).resolve()
        base_text = BaseTextMode(
            root,
            undo_manager,
            session_directory,
            (),
            max_read_bytes=max_read_bytes,
        )
        shell = ShellExecutor(
            root,
            output_directory,
            timeout_seconds=shell_timeout_seconds,
            max_output_bytes=max_shell_output_bytes,
        )
        json_query = JsonQueryExecutor(
            root,
            output_directory,
            json_query_command,
            timeout_seconds=json_query_timeout_seconds,
        )
        ripgrep = ripgrep_executor
        if ripgrep is None:
            ripgrep = RipgrepExecutor(
                root,
                ripgrep_command,
                timeout_seconds=ripgrep_timeout_seconds,
                max_output_bytes=max_ripgrep_output_bytes,
            )
        command_outputs = CommandOutputRegistry(session_directory)
        used_keys = set(undo_manager.keys())
        filesystem = FilesystemExecutor(
            base_text, ripgrep, used_keys, lsp_proposals, workspace_modes.router
        )
        intent_tools = create_lsp_rename_tools(
            root,
            lsp_intent_endpoints,
            proposals=lsp_proposals,
            applier=filesystem,
            workspace_modes=workspace_modes,
        )
        self.tools = (
            FilesystemTool(filesystem),
            RunTool(shell, command_outputs),
            ReadCommandOutputTool(command_outputs),
            JsonQueryTool(json_query),
            RipgrepTool(ripgrep),
            ReadScreenTool(terminal_screen),
            TtyInfoTool(terminal_screen),
            *extra_tools,
            *intent_tools,
        )


class ToolClient(ToolCatalog):
    def __init__(self, server):
        super().__init__(server.tools, server.directory)

    def responses_tools(self):
        return deepcopy(list(super().responses_tools()))


def _format_fs_result(result, operations):
    details = dict(result.details)
    baselines = tuple(details.pop("read_baselines", ()))
    display = []
    # Results follow the executed prefix, even for rejected keys.
    for operation, item in zip(operations, details["results"], strict=False):
        shown = dict(item)
        paths = shown.pop("raw_output_paths", [])
        if paths:
            shown.pop("content", None)
            shown.pop("diff", None)
            if "display_content" in shown:
                shown["content"] = shown.pop("display_content")
        display.append({
            "markdown": _fs_operation_markdown(_safe_fs_display(shown)),
            "raw_output_paths": paths,
            "compact_markdown": _fs_context_summary(operation, item),
            "context_truncated": bool(item.get("truncated")),
        })
    details["fs_display"] = display
    return result._replace(details=details, read_baselines=baselines)


def _fs_tool_result(payload, *, interrupted=False):
    # A batch is not atomic: retain successful operations, but never let a
    # filter or background completion hide a failed or incomplete operation.
    failed = interrupted or any(
        item.get("status") not in FS_SUCCESS_STATUSES
        or "diagnostics_error" in item
        for item in payload["results"]
    )
    return ToolResult(_fs_markdown(payload), failed=failed, details=payload)


def _safe_fs_display(value, field=None):
    if field in {"content", "diff"}:
        return value
    if field in {
        "key",
        "status",
        "reason",
        "path",
        "cwd",
        "hint",
        "error",
        "message",
        "diagnostics_error",
        "op",
        "name",
    }:
        return safe_display_text(value, "details omitted")
    if isinstance(value, dict):
        return {key: _safe_fs_display(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_fs_display(item) for item in value]
    return value


def _fs_markdown(payload):
    parts = ["# fs", "", f"- **execution:** {payload['execution']}"]
    for result in payload["results"]:
        parts.extend(("", _fs_operation_markdown(result)))
    return "\n".join(parts) + "\n"


def _fs_operation_markdown(result):
    key = result.get("key", "operation")
    status = result.get("status", "unknown")
    heading = f"## {key}"
    if status != "ok":
        heading += f" — {status}"
    parts = [heading]
    content_format = result.get("content_format")
    for field, value in result.items():
        if field in {
            "key",
            "status",
            "content_format",
            "raw_output_paths",
            "display_content",
            "context_files",
        }:
            continue
        if field == "content" and content_format == "markdown":
            parts.extend(("", value))
        elif field == "diagnostics":
            parts.extend(_diagnostic_markdown(value))
        elif field == "files":
            parts.extend(_file_result_markdown(value))
        else:
            parts.extend(_markdown_field(field, value))
    return "\n".join(parts)


def _fs_context_summary(operation, result):
    """Use execution metadata, never source text, for exploratory summaries."""
    action = operation.action
    fields = operation.fields
    if (
        not isinstance(action, str)
        or action not in {"read", "glob"}
        or result.get("status") not in FS_SUCCESS_STATUSES
        or result.get("raw_output_paths")
        or "diagnostics" in result
        or "diagnostics_error" in result
        or (
            "output_kind" in result
            and (
                result["output_kind"] != OUTPUT_KIND_UNKNOWN
                or ("hint" in result and "content" not in result)
            )
        )
    ):
        return None
    rows = []
    if action == "glob":
        paths = result.get("paths")
        if not isinstance(paths, list):
            return None
        pattern = _context_text(fields["pattern"])
        suffix = " (truncated)" if result.get("truncated") else ""
        rows.append(f"Listed {pattern}: {len(paths)} paths{suffix}")
        rows.extend(f"  {_context_text(path)}" for path in paths)
        return "\n".join(rows)
    files = result.get("context_files")
    if files is None:
        files = [{"path": result["path"]}]
    requested_range = any(
        fields.get(field) is not None
        for field in ("start_line", "end_line", "head", "tail")
    )
    start_line = fields.get("start_line")
    end_line = fields.get("end_line")
    status = result.get("status")
    for file in files:
        path = _context_text(file["path"])
        first = file.get("start_line")
        last = file.get("end_line")
        if requested_range and first is not None and last is not None:
            if last >= first:
                label = f"{path}:{first}-{last}"
            else:
                label = f"{path} (no selected lines)"
        elif requested_range:
            first = 1 if start_line is None else start_line
            last = "EOF" if end_line is None else end_line
            label = f"{path}:{first}-{last}"
        else:
            suffix = f"; {status}" if status in {"changed", "unchanged"} else ""
            label = f"{path} (whole file{suffix})"
        rows.append(f"Read {label}")
    skipped = result.get("skipped_binary", 0)
    if skipped:
        rows.append(f"Skipped {skipped} binary files")
    return "\n".join(rows)


def _context_text(value):
    text = safe_display_text(value, "details omitted")
    if text.isprintable():
        return text
    return json.dumps(text, ensure_ascii=False)


def _clip_context_row(row):
    row = _context_text(row)
    if len(row) <= TOOL_PREVIEW_LINE_CHARS:
        return row
    return f"{row[: TOOL_PREVIEW_LINE_CHARS - 3]}..."


def _markdown_field(name, value):
    if value is None or value in ([], {}):
        return []
    if isinstance(value, list):
        lines = [f"- **{name}:** {len(value)} entries"]
        lines.extend(
            f"  - {json.dumps(item, ensure_ascii=False)}" for item in value
        )
        return lines
    if isinstance(value, dict):
        return [f"- **{name}:** {len(value)} entries"]
    if isinstance(value, str) and "\n" in value:
        language = "diff" if name == "diff" else "text"
        lines = [f"- **{name}:**", f"  ```{language}"]
        content_lines = value.split("\n")
        if content_lines[-1] == "":
            content_lines.pop()
        lines.extend(f"  {line}" for line in content_lines)
        lines.append("  ```")
        return lines
    return [f"- **{name}:** {value}"]


def _file_result_markdown(files):
    if not isinstance(files, list) or not files:
        return []
    lines = ["", f"Files: {len(files)}", ""]
    for file in files:
        path = file.get("path", "unknown")
        status = file.get("status", "unknown")
        reason = file.get("reason")
        suffix = f": {reason}" if reason else ""
        lines.append(f"- {path} — {status}{suffix}")
    return lines


def _diagnostic_markdown(diagnostics):
    if isinstance(diagnostics, dict):
        entries = []
        for group in diagnostics.values():
            entries.extend(group)
    elif isinstance(diagnostics, list):
        entries = diagnostics
    else:
        return []
    if not entries:
        return []
    lines = ["", f"Diagnostics: {len(entries)}", "", "```text"]
    for entry in entries:
        lines.append(_diagnostic_line(entry))
        for related in entry.get("related_information") or ():
            lines.append(f"  note: {_related_diagnostic_line(related)}")
    lines.append("```")
    return lines


def _diagnostic_line(entry):
    location = _diagnostic_location(entry.get("path"), entry.get("range"))
    severity = SEVERITY_NAMES.get(entry.get("severity"), "note")
    code = entry.get("code")
    label = f"{severity}[{code}]" if code else severity
    return f"{location}: {label}: {entry.get('message', '')}"


def _related_diagnostic_line(entry):
    location = entry.get("location") or {}
    path = entry.get("path") or location.get("uri")
    span = entry.get("range") or location.get("range")
    prefix = _diagnostic_location(path, span)
    return f"{prefix}: {entry.get('message', '')}"


def _diagnostic_location(path, span):
    location = str(path or "unknown")
    if not isinstance(span, dict):
        return location
    start = span.get("start")
    if not isinstance(start, dict):
        return location
    line = start.get("line")
    character = start.get("character")
    if not isinstance(line, int) or not isinstance(character, int):
        return location
    return f"{location}:{line + 1}:{character + 1}"


def _error_result(reason):
    return _status_result({"status": "error", "reason": reason})


def _status_result(details):
    return ToolResult.from_details(
        details,
        failed=details["status"] != "ok",
        exit_code=details.get("exit_code"),
    )


def _op_error(key, reason):
    return {"key": key, "status": "error", "reason": reason}


def _drop_header(lines, is_header):
    index = 1 if lines and is_header(lines[0]) else 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    return lines[index:]


def _trim_fs_header(text):
    lines = _drop_header(text.splitlines(), lambda line: line == "# fs")
    lines = _drop_header(
        lines, lambda line: line.startswith("- **execution:**")
    )
    return "\n".join(lines)

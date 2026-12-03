from pathlib import Path

from clive.editing.lsp_proposals import LspEditProposals
from clive.providers.http import Cancellation
from clive.tools.arguments import split_tool_input
from clive.tools.arguments import ToolInputError
from clive.tools.catalog import ToolEntry
from clive.tools.execution import ToolWork
from clive.tools.result import ToolResult
from clive.tools.server import BuiltinToolServer
from clive.tools.tool import AICallableTool
from clive.workspace_modes import WorkspaceModes


class NamedTestTool(AICallableTool):
    def __init__(self, client, name, *, fields=None, inputs=None):
        super().__init__(name, "Test tool", {"type": "object"})
        self._client = client
        self._fields = fields
        self._inputs = inputs

    def execute(self, cancel, output_path=None):
        return self._client.invoke(
            self._name, self._fields, self._inputs, cancel, output_path
        )

    def from_dict(self, fields, inputs):
        return NamedTestTool(
            self._client, self.name, fields=fields, inputs=inputs
        )

    @property
    def read_only_safe(self):
        assert self._fields is not None
        return self.name == "fs" and all(
            operation.get("op") in ("read", "glob", "diagnostics")
            for operation in self._fields.get("ops", ())
        )


class TestToolClient:
    @property
    def directory(self):
        return Path.cwd()

    def snapshot(self):
        return self

    def entries(self):
        return ()

    def entry(self, definition, tool=None):
        if tool is None:
            tool = NamedTestTool(self, definition["name"])
        return ToolEntry(definition, tool)


def run_tool(
    client,
    name,
    arguments,
    /,
    cancel=None,
    *,
    output_path=None,
    read_context=None,
    instruction_guard=None,
):
    """Exercise a registered tool without imposing model response limits."""
    snapshot = client.snapshot()
    entry = snapshot.find_entry(name)
    if entry is None:
        return ToolResult.error(f"unknown tool {name!r}")

    def read_baselines():
        return read_context

    def capture_guard():
        return instruction_guard

    try:
        fields, options = split_tool_input(
            snapshot.directory, read_baselines, capture_guard, **arguments
        )
        options.validate_key()
        if options.background:
            return ToolResult.error("direct tool calls run synchronously")
        operation = entry.bind(fields, options)
        work = ToolWork(
            operation,
            snapshot.directory,
            shutdown=None,
            cwd=options.cwd,
            output_filter=options.output_filter,
            result_filter=entry.result_filter,
        )
    except ToolInputError as error:
        return error.result
    except (TypeError, ValueError) as error:
        return ToolResult.error(str(error))
    token = Cancellation() if cancel is None else cancel
    result, _status, _elapsed = work.run(token, output_path)
    return result


def make_builtin_server(
    root, undo_manager, output_directory=None, *, modes=(), **options
):
    if "workspace_modes" not in options:
        options["workspace_modes"] = WorkspaceModes(root, lambda _root: modes)
    options.setdefault("shell_timeout_seconds", 120)
    options.setdefault("max_shell_output_bytes", 10000)
    options.setdefault("json_query_command", lambda: ["jaq"])
    options.setdefault("json_query_timeout_seconds", 1)
    options.setdefault("max_read_bytes", 200000)
    options.setdefault("ripgrep_command", lambda: ["rg"])
    options.setdefault("ripgrep_timeout_seconds", 1)
    options.setdefault("max_ripgrep_output_bytes", 1000000)
    if output_directory is None:
        output_directory = root
    if "lsp_proposals" not in options:
        options["lsp_proposals"] = LspEditProposals(output_directory)
    return BuiltinToolServer(root, undo_manager, output_directory, **options)


def execute_tool(tool, arguments, cancel=None, *, directory=None):
    try:
        fields, inputs = split_tool_input(
            Path.cwd() if directory is None else directory, **arguments
        )
        inputs.validate_key()
        if inputs.background:
            return ToolResult.error("direct tool calls run synchronously")
        operation = tool.from_dict(fields, inputs)
    except ToolInputError as error:
        return error.result
    except (TypeError, ValueError) as error:
        return ToolResult.error(str(error))
    token = Cancellation() if cancel is None else cancel
    result, _status, _elapsed = ToolWork(
        operation, Path(inputs.cwd), shutdown=None
    ).run(token)
    return result


def work_for(entry, request, directory, *, shutdown, failure_arguments=None):
    fields, inputs = request
    operation = entry.bind(fields, inputs)
    return ToolWork(
        operation,
        directory,
        shutdown=shutdown,
        expectation=inputs.expectation,
        output_filter=inputs.output_filter,
        result_filter=entry.result_filter,
        cwd=inputs.cwd,
        failure_context=(entry.definition, failure_arguments)
        if failure_arguments is not None
        else None,
    )
